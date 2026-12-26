"""herdr backend: an installed ``herdr`` CLI, nothing bundled.

The adapter calls only the documented subcommands: ``tab create`` prints a
JSON object holding the new tab and pane ids, ``pane run`` runs one command in
a pane, ``pane send-text`` types into it, ``pane read`` reads its output and
``tab close`` closes the tab. Ids come from the CLI output and are stored on
the handle; a pane is never addressed by its label, because labels are not
ids. When the CLI is absent the caller falls back to tmux; this module never
installs or bundles it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, List, Optional, Sequence

from ..log import get_logger
from .mux import MuxError, WorkerHandle

logger = get_logger(__name__)

#: Output lines kept by :meth:`HerdrMux.read`.
TAIL_LINES = 200


def _ids_from(stdout: str) -> dict:
    """The pane and tab ids ``herdr tab create`` printed, or an empty dict.

    The CLI wraps its answer in ``result``: the pane is at
    ``result.root_pane.pane_id`` and the tab at ``result.tab.tab_id``. A flat
    shape is accepted too, so a future CLI change does not silently break here.
    """
    import json

    try:
        data = json.loads((stdout or "").strip())
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    wrapped: Any = data.get("result")
    result: dict = wrapped if isinstance(wrapped, dict) else data
    ids: dict = {}
    root = result.get("root_pane")
    tab = result.get("tab")
    if isinstance(root, dict) and root.get("pane_id"):
        ids["pane_id"] = root["pane_id"]
    elif result.get("pane_id"):
        ids["pane_id"] = result["pane_id"]
    if isinstance(tab, dict) and tab.get("tab_id"):
        ids["tab_id"] = tab["tab_id"]
    elif result.get("tab_id"):
        ids["tab_id"] = result["tab_id"]
    return ids


class _Runner:
    """Subprocess calls, injectable so tests can drive a fake CLI."""

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        return subprocess.run(cmd, **kwargs)


DEFAULT_RUNNER = _Runner()


class HerdrMux:
    """One herdr pane per worker."""

    kind = "herdr"

    def __init__(self, binary: str = "herdr", runner: Optional[_Runner] = None) -> None:
        self.binary = binary
        self.runner = runner or DEFAULT_RUNNER

    def available(self) -> bool:
        try:
            result = self.runner.run([self.binary, "--version"], capture_output=True, text=True)
        except OSError:
            return False
        return result.returncode == 0

    def _cmd(self, *args: str) -> List[str]:
        """A herdr invocation, always through the configured binary."""
        return [self.binary, *args]

    def open_worker(self, name: str, command: Sequence[str], cwd: Path) -> WorkerHandle:
        from .launch import authorize_launch

        refusal = authorize_launch(command, cwd=Path(cwd))
        if refusal:
            raise MuxError(f"worker {name} refused: {refusal}")
        try:
            created = self.runner.run(
                self._cmd("tab", "create", "--cwd", str(cwd), "--label", name, "--no-focus"),
                capture_output=True, text=True, check=True,
            )
            ids = _ids_from(created.stdout)
            pane_id = ids.get("pane_id")
            if not pane_id:
                raise MuxError(f"herdr tab create returned no pane id: {created.stdout.strip()!r}")
            tab_id = ids.get("tab_id") or pane_id
            result = self.runner.run(
                self._cmd("pane", "run", pane_id, *[str(part) for part in command]),
                capture_output=True, text=True, check=True,
            )
            if result.returncode != 0:
                raise MuxError(f"herdr pane run in {pane_id} failed: {result.stderr.strip()}")
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"herdr spawn of {name} failed: {exc}") from exc
        logger.info("mux: herdr opened %s at pane %s", name, pane_id)
        return WorkerHandle(
            name=name, backend=self.kind, target=pane_id, extra={"tab_id": tab_id}
        )

    def send(self, handle: WorkerHandle, text: str) -> None:
        try:
            self.runner.run(
                self._cmd("pane", "send-text", handle.target or handle.name, text),
                capture_output=True, text=True, check=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise MuxError(f"send to {handle.name} failed: {exc}") from exc

    def read(self, handle: WorkerHandle, lines: int = TAIL_LINES) -> str:
        try:
            result = self.runner.run(
                self._cmd("pane", "read", handle.target or handle.name, "--lines", str(int(lines))),
                capture_output=True, text=True,
            )
        except OSError as exc:
            raise MuxError(f"read of {handle.name} failed: {exc}") from exc
        return result.stdout if result.returncode == 0 else ""

    def is_idle(self, handle: WorkerHandle) -> bool:
        """Idle when the agent reports no pending prompt."""
        try:
            result = self.runner.run(
                self._cmd("agent", "wait", handle.target or handle.name, "--idle"),
                capture_output=True, text=True,
            )
        except OSError:
            return False
        return result.returncode == 0

    def close(self, handle: WorkerHandle) -> None:
        tab_id = str(handle.extra.get("tab_id") or handle.target or handle.name)
        try:
            result = self.runner.run(
                self._cmd("tab", "close", tab_id), capture_output=True, text=True
            )
        except OSError as exc:
            raise MuxError(f"close of {handle.name} failed: {exc}") from exc
        if result.returncode != 0:
            raise MuxError(
                f"close of {handle.name} failed: {(result.stderr or '').strip() or result.returncode}"
            )
        logger.info("mux: herdr closed %s", handle.name)
