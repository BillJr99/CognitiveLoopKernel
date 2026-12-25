"""Scale tests: room to grow, no room, the cap, and default-off."""

from __future__ import annotations

from pathlib import Path

import pytest

from clk_harness.config import Paths
from clk_harness.team.scale import Load, Scaler


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    return p


class FixedReader:
    def __init__(self, load: Load) -> None:
        self.load = load

    def read(self) -> Load:
        return self.load


GOOD = Load(load1=0.5, cores=4, mem_free_pct=80.0, disk_free_pct=60.0)


def _scaler(paths: Paths, *, enabled=True, depth=5, active=1, load=None):
    cfg = paths.config / "clk.config.json"
    cfg.write_text(
        '{"team": {"scale": {"enabled": %s, "max_workers": 4}}}' % ("true" if enabled else "false"),
        encoding="utf-8",
    )
    reader = FixedReader(load or GOOD)
    return Scaler(paths, reader=reader, queue_depth=depth, active_workers=active)


def test_scale_up_when_room(paths: Paths) -> None:
    scaler = _scaler(paths)
    result = scaler.should_scale_up()
    assert result["scale"] is True, result


def test_no_scale_when_loaded(paths: Paths) -> None:
    scaler = _scaler(paths, load=Load(load1=9.0, cores=4, mem_free_pct=80.0, disk_free_pct=60.0))
    result = scaler.should_scale_up()
    assert result["scale"] is False
    assert "load" in result["reason"]


def test_cap_respected(paths: Paths) -> None:
    scaler = _scaler(paths, active=4)
    result = scaler.should_scale_up()
    assert result["scale"] is False
    assert "cap" in result["reason"]
    assert scaler.headroom() == 0


def test_off_by_default(paths: Paths) -> None:
    scaler = _scaler(paths, enabled=False)
    assert scaler.enabled() is False
    assert scaler.should_scale_up()["scale"] is False


def test_shallow_queue_does_not_scale(paths: Paths) -> None:
    scaler = _scaler(paths, depth=0)
    assert scaler.should_scale_up()["scale"] is False


def test_low_memory_blocks_scale(paths: Paths) -> None:
    scaler = _scaler(
        paths,
        load=Load(load1=0.2, cores=4, mem_free_pct=5.0, disk_free_pct=60.0),
    )
    result = scaler.should_scale_up()
    assert result["scale"] is False
    assert "memory" in result["reason"]
