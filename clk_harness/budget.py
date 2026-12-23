"""Budget caps and resume state (slice 7, budget part).

One file-backed store at ``.clk/state/budget.json`` holds the configured
limits, what a run has spent so far, and when the run started. A later
``clk`` invocation in the same project loads that file and continues the
count, so a resumed run does not get a fresh budget.

The caps are on by default: ``max_usd``, ``max_iterations``, ``max_hours``
and ``max_tokens``. Missing limits use the defaults. Zero disables a cap.
Each budget section must be a mapping with finite numeric values for known
fields. Invalid data stops the run before dispatch and preserves the saved
file for recovery. Cost is estimated with
:mod:`clk_harness.pricing`; token counts come from provider usage.

No third-party dependency: the persistence layer is a plain JSON file.
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .log import get_logger
from .user_config import load_config

logger = get_logger(__name__)

#: Caps on by default when the config's ``budget:`` block omits them.
DEFAULT_LIMITS: Dict[str, float] = {
    "max_usd": 5.0,
    "max_iterations": 30.0,
    "max_hours": 8.0,
    "max_tokens": 1_000_000.0,
}

_USED_KEYS = ("usd", "iterations", "tokens")


class BudgetError(RuntimeError):
    """The configured or saved budget cannot be used."""


def _atomic_write(path: Path, text: str) -> None:
    """Write through a sibling temp file so a crash cannot tear the store."""
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", delete=False,
    )
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def budget_path(root: Path) -> Path:
    """The resume file for a project's budget."""
    return Path(root) / ".clk" / "state" / "budget.json"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _budget_values(section: str, block: Any, defaults: Dict[str, float]) -> Dict[str, float]:
    """Apply known numeric fields without silently resetting malformed values."""
    if not isinstance(block, dict):
        raise BudgetError(f"{section} must be a mapping")
    values = defaults.copy()
    for key in defaults:
        if key not in block:
            continue
        value = block[key]
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BudgetError(f"{section}.{key} must be a number") from exc
        if isinstance(value, bool) or not math.isfinite(number):
            raise BudgetError(f"{section}.{key} must be a finite number")
        values[key] = number
    return values


@dataclass
class Budget:
    """Configured caps plus what a run has spent. Persisted as JSON."""

    limits: Dict[str, float]
    used: Dict[str, float] = field(
        default_factory=lambda: {"usd": 0.0, "iterations": 0.0, "tokens": 0.0}
    )
    started_at: str = field(default_factory=_now)
    root: Optional[Path] = None
    #: False when the saved file is unreadable: keep the caps for this run
    #: but never overwrite the corrupt state.
    persist: bool = True
    _saved_used: Optional[Dict[str, float]] = field(default=None, repr=False, compare=False)

    @classmethod
    def create(
        cls,
        root: Path,
        *,
        config: Optional[Dict[str, Any]] = None,
        limits: Optional[Dict[str, float]] = None,
    ) -> "Budget":
        """A fresh budget from the project's YAML ``budget:`` block."""
        if config is None:
            config = load_config(Path(root))
        merged = _budget_values("budget", config.get("budget", {}), DEFAULT_LIMITS)
        if limits is not None:
            merged = _budget_values("limits", limits, merged)
        return cls(limits=merged, root=Path(root))

    @classmethod
    def load(
        cls,
        root: Path,
        *,
        config: Optional[Dict[str, Any]] = None,
        limits: Optional[Dict[str, float]] = None,
    ) -> "Budget":
        """Load the saved budget, or create one from config when none exists.

        The saved file wins over the config so a resumed run keeps the
        counts it already spent. ``limits`` overrides only apply to a new
        file (tests and explicit resets).
        """
        path = budget_path(root)
        if not path.is_file():
            budget = cls.create(root, config=config, limits=limits)
            budget._saved_used = budget.used.copy()
            return budget
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            # An existing but unreadable file is never replaced by a fresh
            # zeroed budget: that would silently drop the spend it recorded.
            raise BudgetError(f"{path}: cannot parse saved budget state: {exc}") from exc
        if not isinstance(data, dict):
            raise BudgetError(f"{path}: saved budget state is not a mapping")
        saved_limits = _budget_values(f"{path}: limits", data.get("limits", {}), DEFAULT_LIMITS)
        used = _budget_values(f"{path}: used", data.get("used", {}), dict.fromkeys(_USED_KEYS, 0.0))
        started_at = str(data.get("started_at") or _now())
        return cls(
            limits=saved_limits, used=used, started_at=started_at, root=Path(root),
            _saved_used=used.copy(),
        )

    def charge(self, *, iterations: float = 0, usd: float = 0.0, tokens: float = 0) -> None:
        """Add one iteration's spend. Negative deltas are clamped to zero."""
        self.used["iterations"] += max(0, float(iterations))
        self.used["usd"] += max(0.0, float(usd))
        self.used["tokens"] += max(0, float(tokens))

    def elapsed_hours(self) -> float:
        """Wall-clock hours since the budget was created (resume keeps it)."""
        try:
            start = datetime.fromisoformat(self.started_at)
        except ValueError:
            return 0.0
        return max(0.0, (datetime.now() - start).total_seconds() / 3600.0)

    def exhausted(self) -> Optional[str]:
        """Return the first crossed cap as a reason string, or ``None``.

        A limit of ``0`` means that cap is disabled.
        """
        checks = (
            ("usd", self.used["usd"], self.limits.get("max_usd", 0.0)),
            ("iterations", self.used["iterations"], self.limits.get("max_iterations", 0.0)),
            ("hours", self.elapsed_hours(), self.limits.get("max_hours", 0.0)),
            ("tokens", self.used["tokens"], self.limits.get("max_tokens", 0.0)),
        )
        for name, value, limit in checks:
            if limit and float(value) >= float(limit):
                return f"{name} {float(value):g} >= {float(limit):g}"
        return None

    def save(self, root: Optional[Path] = None) -> Path:
        return self._sync(root, write=True)

    def refresh(self) -> None:
        """Read shared spending under the save lock without publishing local charges."""
        self._sync(self.root, write=False)

    def _sync(self, root: Optional[Path], *, write: bool) -> Path:
        root = root or self.root or Path.cwd()
        target = budget_path(root)
        if not self.persist:
            logger.debug("budget: saved state unreadable; not overwriting it")
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        # Lock the stable sibling because replacing the JSON changes its inode.
        with target.with_suffix(".lock").open("a+b") as lock:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            used = self.used.copy()
            if self._saved_used is not None and target.is_file():
                current = Budget.load(root)
                for key in _USED_KEYS:
                    used[key] = current.used[key] + (used[key] - self._saved_used[key])
                self.started_at = current.started_at
                self.limits = current.limits
                if not write:
                    self._saved_used = current.used
                    self.used.update(used)
            if not write:
                return target
            payload = {"limits": self.limits, "used": used, "started_at": self.started_at}
            _atomic_write(target, json.dumps(payload, indent=2, sort_keys=True) + "\n")
            self.used.update(used)
            self._saved_used = used
        return target


def load_budget(
    root: Path,
    *,
    config: Optional[Dict[str, Any]] = None,
    limits: Optional[Dict[str, float]] = None,
) -> Budget:
    """Convenience wrapper so callers need no class import."""
    return Budget.load(root, config=config, limits=limits)


__all__ = [
    "DEFAULT_LIMITS",
    "Budget",
    "BudgetError",
    "budget_path",
    "load_budget",
]
