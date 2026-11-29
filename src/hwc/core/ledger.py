"""Append-only, hash-chained JSONL run ledger. SACRED format (bump LEDGER_FORMAT_VERSION to change)."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import LEDGER_FORMAT_VERSION

GENESIS = "0" * 64

EVENT_TYPES = frozenset(
    {
        "run_start",  # spec digest/yaml, plugin, models, tool versions, config, acceptance salt
        "oracle_built",  # oracle fingerprint + assurance claims/caveats
        "llm_call",  # purpose, model, request/response blob hashes, token usage
        "candidate",  # label, digest, parent digest, mode (initial|patch|full), unified diff blob
        "patch_failed",
        "format_error",
        "verification",  # per-gate summary, metrics, phase, seed
        "decision",  # accept/reject with metric deltas and scores
        "artifact",
        "run_end",
    }
)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


class Ledger:
    def __init__(self, run_dir: Path, run_id: str) -> None:
        run_dir = Path(run_dir)
        self.run_id = run_id
        self.path = run_dir / "ledger.jsonl"
        self.blob_dir = run_dir / "blobs"
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        self._seq, self._prev = self._tail()

    def _tail(self) -> tuple[int, str]:
        if not self.path.exists():
            return 0, GENESIS
        last = None
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        if last is None:
            return 0, GENESIS
        rec = json.loads(last)
        return int(rec["seq"]), str(rec["hash"])

    def put_blob(self, text: str) -> str:
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        p = self.blob_dir / h
        if not p.exists():
            p.write_text(text, encoding="utf-8")
        return h

    def append(self, type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        if type not in EVENT_TYPES:
            raise ValueError(f"unknown ledger event type {type!r}")
        self._seq += 1
        rec: dict[str, Any] = {
            "v": LEDGER_FORMAT_VERSION,
            "seq": self._seq,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "type": type,
            "data": data or {},
            "prev": self._prev,
        }
        rec["hash"] = hashlib.sha256(canonical(rec).encode("utf-8")).hexdigest()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(canonical(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._prev = rec["hash"]
        return rec

    @staticmethod
    def read(path: Path) -> Iterator[dict[str, Any]]:
        with Path(path).open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)

    @staticmethod
    def verify(path: Path) -> tuple[bool, str]:
        prev, seq = GENESIS, 0
        for rec in Ledger.read(path):
            seq += 1
            body = {k: v for k, v in rec.items() if k != "hash"}
            if rec.get("seq") != seq:
                return False, f"sequence break at record {seq}"
            if rec.get("prev") != prev:
                return False, f"chain break at seq {seq}"
            if hashlib.sha256(canonical(body).encode("utf-8")).hexdigest() != rec.get("hash"):
                return False, f"hash mismatch at seq {seq}"
            prev = rec["hash"]
        return True, f"{seq} records, chain intact"