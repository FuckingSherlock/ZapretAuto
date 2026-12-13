"""Проверка стабильных релизов GitHub отдельно от интерфейса."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from typing import Any, Literal, TypedDict
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


_API_ROOT = "https://api.github.com/"
_ASSET = "ZapretAuto-win-x64.zip"
_MAX_RESPONSE_BYTES = 1024 * 1024
_REPOSITORY = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?/[a-zA-Z0-9._-]{1,100}")
_VERSION = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")

type _State = Literal["disabled", "idle", "checking", "current", "available", "unpublished", "error"]
type _FetchRelease = Callable[[str, float], Mapping[str, Any] | None]


class UpdateStatus(TypedDict):
    state: _State
    current_version: str
    latest_version: str | None
    release_url: str | None
    download_url: str | None
    checked_at: str | None
    message: str | None


def _stable_version(value: str) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(value) if len(value) <= 128 else None
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def build_version() -> str:
    """Версия установленной сборки (в исходниках — из pyproject.toml)."""
    try:
        if getattr(sys, "frozen", False):
            runtime = getattr(sys, "_MEIPASS", None)
            if runtime is None:
                return "unknown"
            raw = (Path(runtime) / "version.txt").read_text(encoding="utf-8")
        else:
            with (Path(__file__).resolve().parents[3] / "pyproject.toml").open("rb") as stream:
                raw = tomllib.load(stream)["project"]["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"
    version = _stable_version(raw.strip().partition("+")[0]) if isinstance(raw, str) else None
    return ".".join(map(str, version)) if version is not None else "unknown"


class _GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: HTTPResponse,
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        # GitHub может перенаправить запрос после переименования репозитория.
        if not newurl.startswith(_API_ROOT):
            raise ValueError("GitHub API перенаправил запрос за пределы api.github.com")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_latest_release(repository: str, timeout: float) -> Mapping[str, Any] | None:
    request = Request(
        f"{_API_ROOT}repos/{repository}/releases/latest",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "ZapretAuto"},
    )
    try:
        with build_opener(_GitHubRedirect()).open(request, timeout=timeout) as response:
            data = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        if exc.code != 404:
            raise
        return None
    if len(data) > _MAX_RESPONSE_BYTES:
        raise ValueError("Слишком большой ответ GitHub API")
    release = json.loads(data)
    if not isinstance(release, dict):
        raise ValueError("GitHub API не вернул объект релиза")
    return release


def _has_update_asset(release: Mapping[str, Any]) -> bool:
    assets = release.get("assets")
    return isinstance(assets, list) and any(
        isinstance(asset, Mapping)
        and asset.get("name") == _ASSET
        and asset.get("state", "uploaded") == "uploaded"
        for asset in assets
    )


class UpdateChecker:
    """Один фоновый поток проверяет релиз, а ручные запросы будят его."""

    def __init__(
        self,
        repository: str,
        current_version: str,
        *,
        interval_seconds: float = 86_400,
        timeout: float = 8.0,
        fetch_release: _FetchRelease = _fetch_latest_release,
    ) -> None:
        self._repository = repository.strip()
        self._current_version = current_version
        self._interval = interval_seconds
        self._timeout = timeout
        self._fetch_release = fetch_release
        self._enabled = bool(_REPOSITORY.fullmatch(self._repository)) and (
            self._repository.rsplit("/", 1)[-1] not in {".", ".."}
        )
        self._condition = threading.Condition()
        self._stopped = False
        self._thread: threading.Thread | None = None
        self._snapshot = self._new_status("idle" if self._enabled else "disabled")
        if not self._enabled:
            self._snapshot["message"] = "Укажите GitHub-репозиторий обновлений в формате owner/repo."

    def _new_status(self, state: _State, message: str | None = None) -> UpdateStatus:
        return {
            "state": state,
            "current_version": self._current_version,
            "latest_version": None,
            "release_url": None,
            "download_url": None,
            "checked_at": None,
            "message": message,
        }

    def status(self) -> UpdateStatus:
        with self._condition:
            return self._snapshot.copy()

    def start(self) -> None:
        with self._condition:
            if self._enabled and not self._stopped and self._thread is None:
                self._schedule_locked()

    def request_check(self) -> UpdateStatus:
        with self._condition:
            if self._enabled and not self._stopped and self._snapshot["state"] != "checking":
                self._schedule_locked()
            return self._snapshot.copy()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify()

    def _schedule_locked(self) -> None:
        self._mark_checking_locked()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="orch-updates", daemon=True)
            self._thread.start()
        else:
            self._condition.notify()

    def _mark_checking_locked(self) -> None:
        checked_at = self._snapshot["checked_at"]
        self._snapshot = self._new_status("checking")
        self._snapshot["checked_at"] = checked_at

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._stopped:
                    return
                self._mark_checking_locked()
            started = time.monotonic()
            result = self._check()
            result["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with self._condition:
                if self._stopped:
                    return
                self._snapshot = result
                self._condition.wait_for(
                    lambda: self._stopped or self._snapshot["state"] == "checking",
                    timeout=max(0.0, self._interval - (time.monotonic() - started)),
                )

    def _check(self) -> UpdateStatus:
        current = _stable_version(self._current_version.partition("+")[0])
        if current is None:
            return self._new_status("error", "Не удалось определить установленную версию.")
        try:
            release = self._fetch_release(self._repository, self._timeout)
        except Exception:
            return self._new_status("error", "Не удалось проверить обновления на GitHub.")

        if release is not None and not isinstance(release, Mapping):
            return self._new_status("error", "GitHub вернул некорректные данные о релизе.")
        if release is None or release.get("draft") or release.get("prerelease"):
            return self._new_status("unpublished", "В GitHub-репозитории пока нет стабильного релиза.")

        tag = release.get("tag_name")
        latest = _stable_version(tag) if isinstance(tag, str) else None
        if latest is None:
            return self._new_status("unpublished", "В GitHub-репозитории пока нет стабильного релиза.")
        if latest <= current:
            return self._new_status("current", "Обновление не требуется.")

        releases_url = f"https://github.com/{self._repository}/releases"
        result = self._new_status("available", f"Доступно обновление {tag}.")
        result["latest_version"] = tag
        result["release_url"] = f"{releases_url}/tag/{tag}"
        if _has_update_asset(release):
            result["download_url"] = f"{releases_url}/download/{tag}/{_ASSET}"
        return result
