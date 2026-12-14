"""Per-run evidence for a later reset; no target data leaves the reader."""
import json
import re
import time
from hashlib import sha256

from orch.core.log_parser import EventType, Patterns
from orch.infra import storage
from orch.infra.logger import log

SECTION_STATS = "learning_order_stats"
_SHA = re.compile("[0-9a-f]{64}")
_BATCH = 64


def _merge(delta):
    """One read/modify/write under the same lock as reset, including across processes."""
    with storage._LOCK:
        db = storage._get_connection_locked()
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT value FROM sections WHERE name=?", (SECTION_STATS,)).fetchone()
            doc = json.loads(row[0]) if row else {"version": 1, "counts": {}}
            if type(doc.get("version")) is not int or doc["version"] != 1:
                raise ValueError("unsupported learning statistics")
            counts = doc["counts"]
            for key, pair in counts.items():
                if (not _SHA.fullmatch(key) or not isinstance(pair, list) or len(pair) != 2
                        or any(type(n) is not int or n < 0 for n in pair)):
                    raise ValueError("invalid learning statistics")
            for key, (ok, fail) in delta.items():
                pair = counts.setdefault(key, [0, 0])
                pair[0] += ok
                pair[1] += fail
            storage._write_json_section_locked(db, SECTION_STATS, doc)
            db.commit()
        except Exception:
            db.rollback()
            raise


class TrialRecorder:
    def __init__(self, layouts):
        self.layouts = layouts or {}
        self.last = {}
        self.pending = {}
        self.size = 0
        self.deadline = time.monotonic() + 1
        self.retry_after = 0

    def observe(self, event):
        # Never use the parser's guessed protocol/strategy for an untagged line.
        ok = event.event_type == EventType.SUCCESS
        if not ok and event.event_type != EventType.FAIL:
            return
        match = (Patterns.success if ok else Patterns.fail).search(event.raw_line or "")
        if not match or not match[1]:
            return
        family = match[1].lower()
        sid, wins, total = map(int, match.group(3, 4, 5))
        if (family != event.l7proto or sid != event.strategy or sid < 1
                or total < 1 or wins > total or (wins == 0 if ok else wins == total)):
            return
        # The runner supplies canonical, non-pass IDs only, never a legacy permutation.
        key = self.layouts.get(family, {}).get(sid)
        if not key or not _SHA.fullmatch(key):
            return
        # Dedup only within this reader lifetime. The full raw SLM identity is
        # needed here because the UI parser normalizes different targets to one.
        token = (family, sid, sha256(match[2].encode()).digest())
        if total <= self.last.get(token, 0):
            return
        self.last[token] = total
        self.pending.setdefault(key, [0, 0])[0 if ok else 1] += 1
        self.size += 1
        now = time.monotonic()
        if now >= self.retry_after and (self.size >= _BATCH or now >= self.deadline):
            self.flush()

    def flush(self):
        if self.pending:
            try:
                _merge(self.pending)
            except Exception:
                self.retry_after = time.monotonic() + 5
                log("Unable to persist learning-order statistics", "ERROR")
                return False
            self.pending.clear()
            self.size = 0
            self.deadline = time.monotonic() + 1
        return True
