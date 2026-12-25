"""Elastic scale-up: one more worker when there is room, never past the cap."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol

from ..config import Paths
from ..log import get_logger

logger = get_logger(__name__)

#: Scale-up is off unless team.scale.enabled says otherwise.
DEFAULT_ENABLED = False


@dataclass
class Load:
    """The figures a scale decision reads."""

    load1: float = 0.0
    cores: int = 1
    mem_free_pct: float = 100.0
    disk_free_pct: float = 100.0


class Reader(Protocol):
    """Supplies :class:`Load`, so tests never touch the real host."""

    def read(self) -> Load:
        ...


def _read_proc() -> tuple:
    """(load1, cores, mem free percent, disk free percent)."""
    try:
        with open("/proc/loadavg", encoding="utf-8") as handle:
            load1 = float(handle.read().split()[0])
    except (OSError, ValueError, IndexError):
        load1 = 99.0
    try:
        cores = len(open("/proc/cpuinfo", encoding="utf-8").read().split("processor"))
    except OSError:
        cores = 1
    mem_free = 0.0
    try:
        fields = {}
        for line in open("/proc/meminfo", encoding="utf-8"):
            key, _, rest = line.partition(":")
            fields[key] = float(rest.split()[0])
        total = fields.get("MemTotal", 0.0)
        if total:
            mem_free = (fields.get("MemAvailable", 0.0) / total) * 100
    except (OSError, ValueError, IndexError):
        pass
    disk_free = 100.0
    try:
        import shutil

        usage = shutil.disk_usage("/")
        disk_free = (usage.free / usage.total) * 100
    except OSError:
        pass
    return load1, max(1, cores), mem_free, disk_free


class HostReader:
    def read(self) -> Load:
        load1, cores, mem_free, disk_free = _read_proc()
        return Load(load1=load1, cores=cores, mem_free_pct=mem_free, disk_free_pct=disk_free)


class Scaler:
    """Decides whether to open one more worker."""

    def __init__(
        self,
        paths: Paths,
        *,
        reader: Optional[Reader] = None,
        queue_depth: int = 0,
        active_workers: int = 0,
    ) -> None:
        self.paths = paths
        self.reader = reader if reader is not None else HostReader()
        self.queue_depth = int(queue_depth)
        self.active_workers = int(active_workers)

    # --- configuration ---------------------------------------------------

    def settings(self) -> Dict[str, Any]:
        """The effective scale settings, with defaults filled in."""
        defaults = {
            "enabled": DEFAULT_ENABLED,
            "max_workers": 4,
            "load_ratio": 1.5,
            "min_mem_free": 20.0,
            "min_disk_free": 15.0,
            "queue_depth": 2,
        }
        try:
            from ..config import load_clk_config

            team = load_clk_config(self.paths).get("team") or {}
            scale = team.get("scale") or {}
            if isinstance(scale, dict):
                for key in defaults:
                    if key in scale:
                        defaults[key] = scale[key]
        except Exception as exc:  # noqa: BLE001 - a bad config keeps the defaults
            logger.warning("scale: could not read team.scale: %s", exc)
        return defaults

    def enabled(self) -> bool:
        setting = self.settings().get("enabled")
        return setting is True or setting == "auto"

    # --- decision --------------------------------------------------------

    def should_scale_up(self, load: Optional[Load] = None) -> Dict[str, Any]:
        """Why one more worker is allowed or refused."""
        cfg = self.settings()
        if not self.enabled():
            return {"scale": False, "reason": "scaling is off"}
        current = self.reader.read() if load is None else load
        max_workers = int(cfg["max_workers"])
        if self.active_workers >= max_workers:
            return {"scale": False, "reason": f"at the worker cap ({max_workers})"}
        if self.queue_depth < int(cfg["queue_depth"]):
            return {"scale": False, "reason": "the queue is not deep enough"}
        if current.load1 >= float(cfg["load_ratio"]) * current.cores:
            return {"scale": False, "reason": "the load ratio is too high"}
        if current.mem_free_pct <= float(cfg["min_mem_free"]):
            return {"scale": False, "reason": "not enough free memory"}
        if current.disk_free_pct <= float(cfg["min_disk_free"]):
            return {"scale": False, "reason": "not enough free disk"}
        return {"scale": True, "reason": "there is room for one more worker"}

    def headroom(self) -> int:
        """How many more workers the cap allows right now."""
        cfg = self.settings()
        return max(0, int(cfg["max_workers"]) - self.active_workers)
