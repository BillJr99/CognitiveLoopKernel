"""Slice 3: receipts for kept results.

A receipt records who verified a kept result and how. It follows an idea from
omega (https://github.com/future-agi/omega, Apache-2.0): the harness keeps a
receipt per verified result instead of trusting the producer's own claim. No
omega code was copied.

Fields: subject (experiment n), sha (commit), producer agent, verifier (agent
or command), kind (command or model), strength (strong: the command ran; weak:
a model opinion), verdict (pass or fail), time.

A receipt where the producer equals the verifier does not count: the producer's
own pass is not a verification. A failed receipt blocks, passes do not outvote,
and a receipt for another sha does not count.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Paths
from ..log import get_logger, log_exception

logger = get_logger(__name__)


@dataclass
class Receipt:
    """One verification of one kept result, tied to one commit sha."""

    subject: str   # experiment n
    sha: str       # commit the receipt is about
    producer: str  # agent that produced the result
    verifier: str  # agent or command that verified it
    kind: str      # command | model
    strength: str  # strong | weak
    verdict: str   # pass | fail
    time: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "subject": self.subject,
            "sha": self.sha,
            "producer": self.producer,
            "verifier": self.verifier,
            "kind": self.kind,
            "strength": self.strength,
            "verdict": self.verdict,
            "time": self.time,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Receipt":
        return cls(
            subject=str(data.get("subject", "")),
            sha=str(data.get("sha", "")),
            producer=str(data.get("producer", "")),
            verifier=str(data.get("verifier", "")),
            kind=str(data.get("kind", "")),
            strength=str(data.get("strength", "")),
            verdict=str(data.get("verdict", "")),
            time=str(data.get("time", "")),
        )


def record(paths: Paths, receipt: Receipt) -> None:
    """Append one receipt to ``.clk/runs/receipts.jsonl``."""
    try:
        runs = Path(paths.runs)
        runs.mkdir(parents=True, exist_ok=True)
        with (runs / "receipts.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt.to_dict()) + "\n")
    except Exception as exc:
        log_exception("orchestration.receipts.record", exc)


def read(paths: Paths) -> List[Receipt]:
    """Every receipt recorded for the project, oldest first."""
    path = Path(paths.runs) / "receipts.jsonl"
    out: List[Receipt] = []
    try:
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                out.append(Receipt.from_dict(data))
    except Exception as exc:
        log_exception("orchestration.receipts.read", exc)
    return out


def counts(receipt: Receipt) -> bool:
    """Whether a receipt counts. The producer's own pass does not."""
    return bool(receipt.producer) and receipt.producer != receipt.verifier


def for_sha(paths: Paths, sha: str) -> List[Receipt]:
    """Every counting receipt for exactly this sha."""
    return [r for r in read(paths) if r.sha == sha and counts(r)]


def has_verification(paths: Paths, sha: str) -> bool:
    """Whether any counting receipt exists for this sha."""
    return bool(for_sha(paths, sha))


def failed(paths: Paths, sha: str) -> List[Receipt]:
    """The counting receipts for this sha whose verdict is fail."""
    return [r for r in for_sha(paths, sha) if r.verdict == "fail"]


def blocks(paths: Paths, sha: str) -> bool:
    """Whether a failed receipt blocks this sha. Passes do not outvote."""
    return bool(failed(paths, sha))


def record_keep(
    paths: Paths,
    subject: str,
    sha: str,
    producer: str,
    verifier: str,
    gate_ok: bool,
    model_ok: bool,
    when: Optional[str] = None,
) -> List[Receipt]:
    """Record the command and model receipts for one kept result."""
    t = when or datetime.now().isoformat(timespec="seconds")
    receipts = [
        Receipt(subject, sha, producer, "command", "command", "strong",
                "pass" if gate_ok else "fail", t),
        Receipt(subject, sha, producer, verifier, "model", "weak",
                "pass" if model_ok else "fail", t),
    ]
    for r in receipts:
        record(paths, r)
    return receipts
