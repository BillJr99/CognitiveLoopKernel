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
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Paths
from ..log import get_logger, log_exception

logger = get_logger(__name__)

#: A verdict only at the START of a line, with an optional label before it.
#: "12 passed, 0 failed", "no failures" and "Fail rate 0%" are not verdicts.
_VERDICT_RE = re.compile(
    r"^[\s>#*_`-]*(?:(?:final\s+)?(?:verdict|result|status|qa)[\s*_`]*[:=-][\s*_`]*)?"
    r"(PASS|FAIL)(?:ED)?(?![\w/])(?!\s*/\s*(?:PASS|FAIL))"
    r"(?!\s*(?:rate|criteria|modes?|cases?)\b)",
    re.IGNORECASE | re.MULTILINE,
)


def parse_verdict(text: str) -> Optional[str]:
    """Read a verifier's explicit verdict: ``"pass"``, ``"fail"`` or None.

    A verdict counts only at the start of a line ("FAIL: login" yes,
    "12 passed, 0 failed" no). Any fail line wins. No verdict line means no model
    receipt at all: an insufficient opinion is never a pass and never a fail.
    """
    if not text:
        return None
    verdicts = [m.group(1).upper() for m in _VERDICT_RE.finditer(text)]
    if not verdicts:
        return None
    if any(v.startswith("FAIL") for v in verdicts):
        return "fail"
    return "pass"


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
    script: str = ""  # checker script path, when a checker wrote one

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
            "script": self.script,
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
            script=str(data.get("script", "")),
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


def for_subject(paths: Paths, subject: str) -> List[Receipt]:
    """Every counting receipt for exactly this experiment subject."""
    return [r for r in read(paths) if r.subject == subject and counts(r)]


def has_verification(paths: Paths, sha: str) -> bool:
    """Whether this sha has a pass and no fail. Passes do not outvote a fail."""
    rs = for_sha(paths, sha)
    return any(r.verdict == "pass" for r in rs) and not any(
        r.verdict == "fail" for r in rs
    )


def record_checker(
    paths: Paths,
    subject: str,
    sha: str,
    producer: str,
    script: str,
    when: Optional[str] = None,
) -> Receipt:
    """Record the command receipt for a passing checker script."""
    receipt = Receipt(
        subject, sha, producer, "checker", "command", "strong", "pass",
        when or datetime.now().isoformat(timespec="seconds"), script=str(script),
    )
    record(paths, receipt)
    return receipt


def record_keep(
    paths: Paths,
    subject: str,
    sha: str,
    producer: str,
    verifier: str,
    gate_ok: bool,
    model_verdict: Optional[str],
    when: Optional[str] = None,
) -> List[Receipt]:
    """Record the command receipt for a kept result, and the model receipt
    when the verifier gave an explicit verdict.

    A verifier that returned no text, or text with no explicit PASS or FAIL,
    leaves no model receipt: an insufficient opinion is never a pass and never
    a fail.
    """
    t = when or datetime.now().isoformat(timespec="seconds")
    receipts = [
        Receipt(subject, sha, producer, "command", "command", "strong",
                "pass" if gate_ok else "fail", t),
    ]
    if model_verdict is not None:
        receipts.append(
            Receipt(subject, sha, producer, verifier, "model", "weak",
                    model_verdict, t)
        )
    for r in receipts:
        record(paths, r)
    return receipts
