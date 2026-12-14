"""Build the portable engine from pinned sources. Never run the installer or driver."""
from __future__ import annotations

import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
CACHE = ROOT / "build" / "engine-cache"
GUI = "https://github.com/zapret-discordyoutube/zapretgui/releases/download/21.1.7.313/"
REVISION = "f01107c385e60de5f6df7512720e11a2ebfc4f6d"
PROFILE_SHA256 = "0b11567a1f6b34277d8e570bac5e5aa833b3c588e06f02e00589aff421c86c69"
SOURCES = {
    "zapret.tar.gz": (
        "https://codeload.github.com/zapret-discordyoutube/zapret2-fork/tar.gz/" + REVISION,
        "0f24f9d616d3cb5a68c65cd8eb3d9cf974bed9c010c18fa998e3cab3363fe739",
    ),
    "luajit.tar.gz": (
        "https://codeload.github.com/openresty/luajit2/tar.gz/refs/tags/v2.1-20250826",
        "5a49743ad6ce4b7f19aac71b55a08052c1feb62750f051982082c12bf62f39c0",
    ),
    "zlib.tar.gz": (
        "https://codeload.github.com/madler/zlib/tar.gz/refs/tags/v1.3.2",
        "b99a0b86c0ba9360ec7e78c4f1e43b1cbdf1e6936c8fa0f6835c0cd694a495a1",
    ),
    "WinDivert-src.zip": (
        "https://codeload.github.com/basil00/WinDivert/zip/refs/tags/v2.2.2",
        "65ec79c9e6afa99f648a3f4d1f6db794640b40d0b65bd438770ea503ee14ecb7",
    ),
    "WinDivert-bin.zip": (
        "https://github.com/basil00/WinDivert/releases/download/v2.2.2/WinDivert-2.2.2-A.zip",
        "63cb41763bb4b20f600b6de04e991a9c2be73279e317d4d82f237b150c5f3f15",
    ),
    "installer.exe.download": (
        GUI + "Zapret2Setup_DEV_21_1_7_313.exe",
        "501fbb04a3d892241e2d10c5f718a8a447faec19db8a407f52eb290971f372d4",
    ),
    "update-manifest.json": (
        GUI + "update-manifest.json",
        "fdef6c6b464a21072dba092f5f2b012338d8ab4ef99d1646781233ab9ebaeaf6",
    ),
}


def verified(payload: bytes, digest: str, label: str) -> bytes:
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError(f"Bad SHA-256: {label}")
    return payload


def fetch(name: str) -> Path:
    url, digest = SOURCES[name]
    file = CACHE / name
    if file.exists():
        verified(file.read_bytes(), digest, name)
    else:
        with urlopen(Request(url, headers={"User-Agent": "ZapretAuto-build"}), timeout=90) as response:
            payload = response.read(64 * 1024 * 1024)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(verified(payload, digest, name))
    return file


def native(work: Path, exe: Path, licenses: Path) -> None:
    deps = work / "deps/x86_64/src"
    for filename in ("zapret.tar.gz", "luajit.tar.gz", "zlib.tar.gz"):
        with tarfile.open(fetch(filename)) as archive:
            archive.extractall(work if filename == "zapret.tar.gz" else deps, filter="data")
    engine = work / "engine"
    (work / ("zapret2-fork-" + REVISION)).rename(engine)
    (work / "flow.patch").write_bytes((PACKAGING / "winws2-flow-pid.patch").read_bytes().replace(b"\r\n", b"\n"))
    with ZipFile(fetch("WinDivert-bin.zip")) as package:
        header = package.read("WinDivert-2.2.2-A/include/windivert.h")
        local = (engine / "nfq2/windows/windivert/windivert.h").read_bytes()
        if header.replace(b"\r\n", b"\n") != local.replace(b"\r\n", b"\n"):
            raise ValueError("WinDivert SDK mismatch")
        for filename in ("WinDivert.dll", "WinDivert64.sys"):
            (exe / filename).write_bytes(package.read("WinDivert-2.2.2-A/x64/" + filename))
        (licenses / "WinDivert-LICENSE.txt").write_bytes(package.read("WinDivert-2.2.2-A/LICENSE"))
    shutil.copyfile(fetch("WinDivert-src.zip"), licenses / "WinDivert-2.2.2-source.zip")
    if (engine / "docs/LICENSE.txt").read_text() != (PACKAGING / "licenses/zapret2-MIT.txt").read_text():
        raise ValueError("Check upstream zapret2 license")
    for src, name in (
        (deps / "luajit2-2.1-20250826/COPYRIGHT", "LuaJIT-COPYRIGHT.txt"),
        (deps / "zlib-1.3.2/LICENSE", "zlib-LICENSE.txt"),
    ):
        shutil.copyfile(src, licenses / name)
    entries = []
    for path in ("crypto/sha.h", "kavl.h", "uthash.h", "winnative/include/sys/queue.h",
                 "windows/netinet/ip_icmp.h", "windows/netinet/icmp6.h"):
        text = (engine / "nfq2" / path).read_text(encoding="utf-8")
        offset = text.index("*/", text.index("Copyright"))
        entries.append(path + "\n" + text[:offset + 2])
    (licenses / "zapret2-headers.txt").write_text("\n\n".join(entries) + "\n", encoding="utf-8")
    bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
    shell = os.environ.get("GIT_BASH", str(bash))
    subprocess.run([shell, "--noprofile", "--norc", (ROOT / "scripts/build_winws.sh").as_posix()],
                   cwd=work, check=True)
    binary = engine / "binaries/my/winnative-x86_64/winws2.exe"
    raw = binary.read_bytes()
    pe = int.from_bytes(raw[60:64], "little")
    if raw[:2] != b"MZ" or raw[pe:pe + 6] != b"PE\0\0\x64\x86" or b"WinDivert.dll" not in raw:
        raise ValueError("Expected AMD64 engine with an external WinDivert.dll")
    (exe / "winws2.exe").write_bytes(raw)



# Offsets in the uncompressed single LZMA2 stream of this exact Inno Setup build.
# The explicit allow-list includes only the runtime data and four importable catalogs.
# No scripts or binaries from the installer run. No executable files are copied from it.
_ALLOWED = re.compile(
    r"(?:lua/[\w.-]+\.(?:lua|txt)|bin/[\w.-]+\.bin|windivert\.filter/windivert_part\.[\w.-]+\.txt"
    r"|system/strategy_catalogs/winws2/(?:http80|tcp|udp|voice)\.txt)", re.ASCII
)


def resources(destination: Path) -> None:
    inventory = json.loads((PACKAGING / "engine-resources.json").read_bytes())
    original = json.loads(fetch("update-manifest.json").read_bytes())
    upstream = {record["path"]: record for record in original["files"]}
    installer = fetch("installer.exe.download").read_bytes()
    verified(installer, original["installer"]["sha256"], "installer")
    decoder = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA2, "dict_size": 1 << 26}]
    )
    stream = decoder.decompress(installer[868869:44329634], max_length=181625499)
    if len(stream) != 181625498 or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid resource stream")
    for path, (offset, size, sha) in inventory.items():
        if not _ALLOWED.fullmatch(path) or not path.isascii() or ".." in path:
            raise ValueError(f"Unexpected resource: {path}")
        meta = upstream.get(path, {})
        if size != meta.get("size") or sha != meta.get("sha256") or offset < 0:
            raise ValueError(f"Not in the pinned upstream manifest: {path}")
        target = destination / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(verified(stream[offset:offset + size], sha, path))
    # Keep upstream verification above intact. The single project-owned
    # overlay is a static template, never a generated or learned runtime.
    template = verified((PACKAGING / "circular-config.txt").read_bytes(),
                        PROFILE_SHA256, "ZapretAuto profiles")
    config = template.decode("utf-8")
    for path in re.findall(r"(?:bin|lua|windivert\.filter)/[A-Za-z0-9._-]+", config):
        if path != "lua/whitelist.txt" and path not in inventory:
            raise ValueError(f"Missing static dependency: {path}")
    (destination / "lua/circular-config.txt").write_bytes(template)


def stage_engine(runtime: Path) -> None:
    licenses = runtime / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)
    engine = runtime / "engine"
    (engine / "exe").mkdir(parents=True)
    resources(engine)
    with tempfile.TemporaryDirectory(prefix="za-build-") as tmp:
        native(Path(tmp), engine / "exe", licenses)
    entries = [
        f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.relative_to(engine).as_posix()}\n"
        for file in sorted(engine.rglob("*")) if file.is_file()
    ]
    (licenses / "engine-SHA256.txt").write_text("".join(entries), encoding="utf-8", newline="\n")
    print(f"Portable engine: {len(entries)} pinned files in {engine}")
