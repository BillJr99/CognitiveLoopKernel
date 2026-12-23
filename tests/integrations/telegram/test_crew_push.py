"""Crew notices: who gets them, when, and what survives a failure (s15 review).

Fakes only: no Telegram, no token, no network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from clk_harness.config import Paths
from clk_harness.integrations.telegram import bot as bot_mod
from clk_harness.integrations.telegram import crew_push
from clk_harness.orchestration.crew.digest import get_mode, set_mode

LEAK = "secret-inside-url"


@pytest.fixture
def ws(tmp_path: Path, monkeypatch) -> Path:
    base = tmp_path / "workspaces"
    for name in ("ws1", "ws2"):
        (base / name / ".clk" / "state" / "crew").mkdir(parents=True)
        set_mode(Paths(root=base / name), afk=True, quiet=False)
    monkeypatch.setenv("CLK_WORKSPACES_DIR", str(base))
    return base / "ws1"


def queue(root: Path, *events) -> None:
    path = root / ".clk" / "state" / "crew" / "wake_queue.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


def wake(n, kind="blocked", message="") -> dict:
    return {"id": f"e{n}", "kind": kind, "task": f"t{n}", "message": message}


def make_state(*chats, allow=(1, 2), client=None):
    state = bot_mod.BotState(client, set(allow), workspace="ws1", activity_log=None, token="TEST-TOKEN")
    state.subscribers = set(chats or (1,))
    return state


class Telegram:
    """Records sends; `hook(n, chat_id, text)` runs first and may raise."""

    def __init__(self, hook=None):
        self.hook = hook
        self.calls = 0
        self.sent = []

    async def send_message(self, chat_id, text):
        self.calls += 1
        if self.hook:
            self.hook(self.calls, chat_id, text)
        self.sent.append((chat_id, text))


def drive(state, telegram, polls: int = 3) -> None:
    """Run the crew push task for `polls` polls without real waiting."""

    async def main():
        real_sleep = asyncio.sleep
        done = asyncio.Event()
        count = 0

        async def fake_sleep(_seconds):
            nonlocal count
            count += 1
            if count >= polls:
                done.set()
                await asyncio.Event().wait()
            await real_sleep(0)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(asyncio, "sleep", fake_sleep)
            task = asyncio.create_task(
                bot_mod._push_crew_wakes(SimpleNamespace(bot=telegram), state)
            )
            waiter = asyncio.create_task(done.wait())
            await asyncio.wait({task, waiter}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if task.done():
                task.result()
                raise AssertionError("the push task ended on its own")
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(main())


def fake_update(chat_id, chat_type, user_id=1):
    replies = []

    async def send_message(text):
        replies.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type, send_message=send_message),
        effective_user=SimpleNamespace(id=user_id),
    )
    return update, replies


def context_for(state, *args):
    return SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data={"state": state}))


CREW_COMMANDS = ["cmd_crew", "cmd_ahoy", "cmd_bearings", "cmd_quiet", "cmd_afk"]


# 1: private chats of allowed users only


def test_notices_never_go_to_a_group_or_an_unlisted_chat(ws):
    queue(ws, wake(1))
    telegram = Telegram()
    drive(make_state(-100, 9, 1), telegram)
    assert [chat for chat, _ in telegram.sent] == [1]


@pytest.mark.parametrize("name", CREW_COMMANDS)
def test_crew_commands_refuse_a_group(ws, name):
    set_mode(Paths(root=ws), afk=False)
    state = make_state()
    update, replies = fake_update(-100, "group")
    asyncio.run(getattr(bot_mod, name)(update, context_for(state)))
    assert len(replies) == 1 and "private chat" in replies[0], replies
    assert get_mode(Paths(root=ws)).to_dict() == {"quiet": False, "afk": False}


def test_subscribe_is_refused_in_a_group(ws):
    state = make_state(1)
    update, replies = fake_update(-100, "supergroup")
    asyncio.run(bot_mod.cmd_subscribe(update, context_for(state)))
    assert -100 not in state.subscribers
    assert "private chat" in replies[0]


# 2: recheck before every send


@pytest.mark.parametrize("change", ["unsubscribe", "workspace", "afk_off"])
def test_a_change_during_a_send_stops_the_batch(ws, change):
    queue(ws, wake(1), wake(2))
    state = make_state(1)

    def hook(*_):
        if change == "unsubscribe":
            state.subscribers.discard(1)
        elif change == "workspace":
            state.chat_workspace[1] = "ws2"
        else:
            set_mode(Paths(root=ws), afk=False)

    telegram = Telegram(hook)
    drive(state, telegram)
    assert telegram.calls == 1


# 3: a remote API has its own crew state


def test_a_remote_api_refuses_crew_commands_and_notices(ws):
    queue(ws, wake(1))
    remote = SimpleNamespace(base_url="http://api.example.invalid:8001")
    state = make_state(1, client=remote)
    update, replies = fake_update(1, "private")
    asyncio.run(bot_mod.cmd_afk(update, context_for(state, "off")))
    assert "this computer" in replies[0], replies
    assert get_mode(Paths(root=ws)).afk is True
    telegram = Telegram()
    drive(state, telegram)
    assert telegram.calls == 0


# 4: transient failures back off, definite ones turn the chat off


class RetryAfter(Exception):
    retry_after = 3600


class Forbidden(Exception):
    pass


class BadRequest(Exception):
    pass


@pytest.mark.parametrize("error", [RetryAfter("flood"), ConnectionError("down")])
def test_a_transient_failure_stops_the_batch_and_keeps_the_chat(ws, error):
    queue(ws, *[wake(n) for n in range(8)])
    state = make_state(1)

    def hook(*_):
        raise error

    telegram = Telegram(hook)
    drive(state, telegram, polls=10)
    assert telegram.calls == 1
    assert state.subscribers == {1}


@pytest.mark.parametrize(
    "error", [Forbidden("bot was blocked by the user"), BadRequest("Chat not found")]
)
def test_a_definite_failure_turns_the_chat_off_until_it_subscribes_again(ws, error):
    queue(ws, wake(1), wake(2))
    state = make_state(1)

    def hook(*_):
        raise error

    telegram = Telegram(hook)
    drive(state, telegram)
    assert telegram.calls == 1
    assert state.subscribers == set()
    update, _ = fake_update(1, "private")
    asyncio.run(bot_mod.cmd_subscribe(update, context_for(state)))
    telegram = Telegram()
    drive(state, telegram)
    assert len(telegram.sent) == 2


# 5: exception text can hold the bot token


def test_send_errors_are_logged_without_their_text(ws, caplog):
    queue(ws, wake(1))

    def hook(*_):
        raise ConnectionError(f"POST https://host/bot{LEAK}/sendMessage failed")

    with caplog.at_level(logging.DEBUG):
        drive(make_state(1), Telegram(hook))
    assert "ConnectionError" in caplog.text
    assert LEAK not in caplog.text


def test_the_activity_push_logs_no_exception_text(ws, caplog, monkeypatch):
    async def events(_path):
        yield {"event": "error", "message": "x"}

    monkeypatch.setattr(bot_mod, "interesting_events", events)
    state = make_state(1)
    state.activity_log = ws / "activity.jsonl"

    def hook(*_):
        raise ConnectionError(LEAK)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(bot_mod._push_loop(SimpleNamespace(bot=Telegram(hook)), state))
    assert "ConnectionError" in caplog.text
    assert LEAK not in caplog.text


def test_the_overnight_notice_logs_no_exception_text(caplog):
    class Client:
        def _c(self):
            return self

        async def get(self, *_a, **_k):
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"end_state": {"run_id": "r1"}}
            )

    class Chat:
        id = 1

        async def send_message(self, _text):
            raise ConnectionError(LEAK)

    async def no_wait(_seconds):
        return None

    with caplog.at_level(logging.DEBUG):
        asyncio.run(
            bot_mod._watch_overnight_completion(
                make_state(client=Client()), Chat(), "ws1", "nightly", "r1", sleep=no_wait
            )
        )
    assert "ConnectionError" in caplog.text
    assert LEAK not in caplog.text


def test_main_keeps_request_urls_out_of_the_log(monkeypatch):
    """httpx logs every request URL at INFO, and a Telegram URL holds the token."""
    logger = logging.getLogger("httpx")
    monkeypatch.setattr(logger, "level", logging.NOTSET)
    monkeypatch.delenv("CLK_TELEGRAM_BOT_TOKEN", raising=False)
    bot_mod.main(["--check-config"])
    assert logger.level >= logging.WARNING


# 6: quiet holds back routine notices only


def test_quiet_still_sends_urgent_notices(ws):
    set_mode(Paths(root=ws), quiet=True)
    queue(ws, wake(1, "done"), wake(2, "stale"), wake(3, "wedge"), wake(4, "needs-decision"))
    state = make_state(1)
    telegram = Telegram()
    drive(state, telegram)
    assert [text.split(":")[1].split()[0] for _, text in telegram.sent] == ["t3", "t4"]
    set_mode(Paths(root=ws), quiet=False)
    telegram = Telegram()
    drive(state, telegram)
    assert len(telegram.sent) == 2, "held notices arrive when quiet ends"


# 7: receipts


def test_receipts_are_kept_for_every_queued_event(ws, monkeypatch):
    monkeypatch.setattr(crew_push, "SEEN_PER_CHAT", 3)
    queue(ws, *[wake(n) for n in range(10)])
    first = Telegram()
    drive(make_state(1, 2), first)
    assert len(first.sent) == 20
    again = Telegram()
    drive(make_state(1, 2), again)
    assert again.sent == []


# 8: long notices


def test_a_long_notice_is_split_and_marked_seen_after_the_last_part(ws):
    queue(ws, wake(1, message="x" * 5000 + " THE-END"))

    def hook(n, *_):
        if n == 2:
            raise ConnectionError("down")

    failing = Telegram(hook)
    drive(make_state(1), failing)
    retry = Telegram()
    drive(make_state(1), retry)
    assert "".join(text for _, text in retry.sent).endswith("THE-END")
    assert all(len(text) <= 4096 for _, text in retry.sent)


# 9: a broken receipt file, and the task itself


def test_a_broken_receipt_file_does_not_end_the_push_task(ws):
    (ws / ".clk" / "state" / "crew" / "wake_seen.jsonl").write_bytes(b"\xff\xfe\n[\n")
    queue(ws, wake(1))
    telegram = Telegram()
    drive(make_state(1), telegram)
    assert len(telegram.sent) == 1


def test_a_stopped_task_is_logged_without_its_error_text(caplog):
    async def main():
        async def boom():
            raise RuntimeError(LEAK)

        task = asyncio.create_task(boom())
        bot_mod._log_when_stopped(task, "crew push")
        await asyncio.wait({task})
        await asyncio.sleep(0)

    with caplog.at_level(logging.DEBUG, logger="clk.telegram"):
        asyncio.run(main())
    assert "crew push stopped" in caplog.text and "RuntimeError" in caplog.text
    assert LEAK not in "".join(r.getMessage() for r in caplog.records if r.name == "clk.telegram")


# 10: one read per workspace per poll, off the event loop


def test_each_queue_is_read_once_per_poll_off_the_event_loop(ws, monkeypatch):
    queue(ws, wake(1))
    threads = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        if self.name == "wake_queue.jsonl":
            threads.append(threading.current_thread())
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    drive(make_state(1, 2), Telegram(), polls=3)
    assert len(threads) == 3
    assert threading.main_thread() not in threads


# The pusher itself


def test_backoff_and_rate_limit_expire_and_a_split_notice_resumes(ws):
    queue(ws, wake(1, message="x" * 5000))
    now = [0.0]
    errors = {2: ConnectionError("down"), 3: RetryAfter("flood")}

    def hook(n, *_):
        if n in errors:
            raise errors[n]

    telegram = Telegram(hook)
    pusher = crew_push.CrewPusher(make_state(1), telegram, clock=lambda: now[0])
    for seconds, calls in ((0, 2), (1, 2), (3, 3), (3602, 3), (3604, 5), (3700, 5)):
        now[0] = seconds
        asyncio.run(pusher.poll())
        assert telegram.calls == calls, seconds
    assert len(telegram.sent) == 3, "each part once"


def test_the_queue_is_read_incrementally_and_again_after_a_rewrite(ws):
    workspace = crew_push.Workspace(ws)
    workspace.read()
    assert workspace.events == {}
    queue(ws, wake(1), wake(2))
    workspace.read()
    assert list(workspace.events) == ["e1", "e2"]
    with workspace.queue.open("a", encoding="utf-8") as handle:
        handle.write('{"id": "e3"')  # half written
    workspace.read()
    assert list(workspace.events) == ["e1", "e2"]
    with workspace.queue.open("a", encoding="utf-8") as handle:
        handle.write("}\n")
    workspace.read()
    assert list(workspace.events) == ["e1", "e2", "e3"]
    # A drain replaces the file, here with one that is longer than before.
    workspace.queue.write_text(
        json.dumps(wake(4, message="y" * 500)) + "\n", encoding="utf-8"
    )
    workspace.read()
    assert list(workspace.events) == ["e4"]
    workspace.queue.unlink()
    workspace.read()
    assert workspace.events == {}


def test_old_receipts_are_trimmed_per_chat(ws, monkeypatch):
    monkeypatch.setattr(crew_push, "SEEN_PER_CHAT", 2)
    workspace = crew_push.Workspace(ws)
    for n in range(5):
        workspace.record(1, f"e{n}")
    workspace.record(2, "e0")
    workspace.compact()
    reloaded = crew_push.Workspace(ws)
    reloaded.read()
    assert {chat: list(ids) for chat, ids in reloaded.seen.items()} == {1: ["e3", "e4"], 2: ["e0"]}


@pytest.mark.parametrize(
    "url, local",
    [
        ("http://127.0.0.1:8001", True),
        ("http://localhost:8001", True),
        ("http://[::1]:8001", True),
        ("http://0.0.0.0:8001", True),
        ("http://192.0.2.7:8001", False),
        ("http://clk-api:8001", False),
    ],
)
def test_which_api_urls_are_this_computer(url, local):
    assert crew_push.api_is_local(SimpleNamespace(base_url=url)) is local


def test_old_push_skips_an_unlisted_chat(ws, monkeypatch):
    async def events(_path):
        yield {"event": "error", "message": "x"}

    monkeypatch.setattr(bot_mod, "interesting_events", events)
    state = make_state(-100, 1)
    state.activity_log = ws / "activity.jsonl"
    telegram = Telegram()
    asyncio.run(bot_mod._push_loop(SimpleNamespace(bot=telegram), state))
    assert [chat for chat, _ in telegram.sent] == [1]


def test_a_failing_poll_does_not_end_the_push_task(ws, monkeypatch):
    real = crew_push.workspace_root
    failures = [OSError("name too long")]

    def flaky(workspace):
        if failures:
            raise failures.pop()
        return real(workspace)

    monkeypatch.setattr(crew_push, "workspace_root", flaky)
    queue(ws, wake(1))
    telegram = Telegram()
    drive(make_state(1), telegram)
    assert len(telegram.sent) == 1


# A message Telegram rejects for its content


def test_a_rejected_notice_is_dropped_and_later_ones_arrive(ws, caplog):
    queue(ws, wake(1, message="bad"), wake(2))

    def hook(_n, _chat, text):
        if "bad" in text:
            raise BadRequest(f"Message rejected {LEAK}")

    telegram = Telegram(hook)
    state = make_state(1)
    with caplog.at_level(logging.DEBUG):
        drive(state, telegram)
    texts = [text for _, text in telegram.sent]
    assert texts == ["A crew notice could not be shown.", "Crew blocked: t2"]
    assert telegram.calls == 4, "the bad one twice, the notice, the good one"
    assert "BadRequest" in caplog.text and LEAK not in caplog.text
    again = Telegram(hook)
    drive(state, again)
    assert again.calls == 0, "a dropped notice is not tried again"


def test_a_rejected_notice_is_retried_once_as_plain_text(ws):
    queue(ws, wake(1, message="odd\x00\x1b text"))

    def hook(_n, _chat, text):
        if "\x00" in text:
            raise BadRequest("Text must be encoded in UTF-8")

    telegram = Telegram(hook)
    drive(make_state(1), telegram)
    assert telegram.sent == [(1, "Crew blocked: t1\nodd text")]


# Delta review of 4a1de84b


def test_a_dropped_notice_stays_unseen_until_its_replacement_went_out(ws):
    queue(ws, wake(1, message="bad"))

    def hook(_n, _chat, text):
        if "bad" in text:
            raise BadRequest("rejected")
        raise ConnectionError("down")

    drive(make_state(1), Telegram(hook))
    after_restart = Telegram()
    drive(make_state(1), after_restart)
    assert after_restart.sent == [(1, "A crew notice could not be shown.")]
    again = Telegram()
    drive(make_state(1), again)
    assert again.sent == []


def test_one_unreadable_workspace_does_not_stop_the_others(ws, monkeypatch):
    real = crew_push.workspace_root

    def flaky(workspace):
        if workspace == "ws2":
            raise OSError("stale handle")
        return real(workspace)

    monkeypatch.setattr(crew_push, "workspace_root", flaky)
    queue(ws, wake(1))
    state = make_state(1, 2)
    state.chat_workspace = {1: "ws2"}
    telegram = Telegram()
    drive(state, telegram)
    assert [chat for chat, _ in telegram.sent] == [2]


def test_a_restart_in_a_split_notice_does_not_repeat_parts(ws):
    queue(ws, wake(1, message="x" * 5000 + " THE-END"))

    def hook(n, *_):
        if n == 2:
            raise ConnectionError("down")

    first = Telegram(hook)
    drive(make_state(1), first)
    rest = Telegram()
    drive(make_state(1), rest)
    whole = "".join(text for _, text in first.sent + rest.sent)
    assert whole == crew_push.format_wake(wake(1, message="x" * 5000 + " THE-END"))


def test_part_progress_belongs_to_one_workspace(ws):
    queue(ws, wake(1, message="x" * 5000))
    queue(ws.parent / "ws2", wake(1, message="other"))

    def hook(n, *_):
        if n == 2:
            raise ConnectionError("down")

    telegram = Telegram(hook)
    state = make_state(1)
    now = [0.0]
    pusher = crew_push.CrewPusher(state, telegram, clock=lambda: now[0])
    asyncio.run(pusher.poll())
    state.chat_workspace[1] = "ws2"
    now[0] = 1000.0
    asyncio.run(pusher.poll())
    assert telegram.sent[-1] == (1, "Crew blocked: t1\nother")


def push_activity(ws, monkeypatch, state, telegram) -> None:
    async def events(_path):
        yield {"event": "error", "message": "x"}

    monkeypatch.setattr(bot_mod, "interesting_events", events)
    state.activity_log = ws / "activity.jsonl"
    asyncio.run(bot_mod._push_loop(SimpleNamespace(bot=telegram), state))


class ShortRetryAfter(Exception):
    retry_after = 0.2


def test_a_rate_limited_activity_notice_is_kept_and_sent_later(ws, monkeypatch):
    times = []

    def hook(n, *_):
        times.append(time.monotonic())
        if n == 1:
            raise ShortRetryAfter("flood")

    telegram = Telegram(hook)
    push_activity(ws, monkeypatch, make_state(1), telegram)
    assert len(telegram.sent) == 1
    assert times[1] - times[0] >= 0.19


def test_activity_notices_wait_out_a_crew_rate_limit(ws, monkeypatch):
    queue(ws, wake(1))

    def hook(*_):
        raise ShortRetryAfter("flood")

    state = make_state(1)
    asyncio.run(crew_push.CrewPusher(state, Telegram(hook)).poll())
    started = time.monotonic()
    telegram = Telegram()
    push_activity(ws, monkeypatch, state, telegram)
    assert len(telegram.sent) == 1
    assert time.monotonic() - started >= 0.15


def test_a_rate_limit_skips_formatting_until_it_ends(ws, monkeypatch):
    queue(ws, wake(1))
    state, telegram = make_state(1), Telegram()
    state.rate_limited_until = 50.0
    now, formatted = [0.0], []
    real = crew_push.format_wake
    monkeypatch.setattr(crew_push, "format_wake", lambda item: formatted.append(1) or real(item))
    pusher = crew_push.CrewPusher(state, telegram, clock=lambda: now[0])
    asyncio.run(pusher.poll())
    assert not formatted and not telegram.sent
    now[0] = 51.0
    asyncio.run(pusher.poll())
    assert len(telegram.sent) == 1


def test_receipts_are_written_off_the_event_loop(ws, monkeypatch):
    queue(ws, wake(1))
    threads = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        if self.name == "wake_seen.jsonl":
            threads.append(threading.current_thread())
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    drive(make_state(1), Telegram())
    assert threads and threading.main_thread() not in threads


@pytest.mark.parametrize("name", CREW_COMMANDS)
def test_crew_commands_touch_task_files_off_the_event_loop(ws, monkeypatch, name):
    from clk_harness.orchestration.crew.state import create_task

    create_task(Paths(root=ws), "t1", title="demo")
    threads = []
    real_open = Path.read_text

    def spy(self, *args, **kwargs):
        if ".clk" in self.parts:
            threads.append(threading.current_thread())
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    update, replies = fake_update(1, "private")
    asyncio.run(getattr(bot_mod, name)(update, context_for(make_state())))
    assert replies
    assert threading.main_thread() not in threads


# Delivered notices do not stay in memory


def loaded(state) -> list:
    """Drive one pusher for a few polls; the notices it still holds in memory."""
    pusher = crew_push.CrewPusher(state, state.telegram)

    async def main():
        for _ in range(3):
            await pusher.poll()

    asyncio.run(main())
    return [event_id for w in pusher.workspaces.values() for event_id in w.events]


def test_a_notice_leaves_memory_once_every_chat_has_it(ws):
    queue(ws, *[wake(n) for n in range(5)], wake(5, kind="done"))
    state = make_state(1, 2)
    state.telegram = Telegram()
    assert loaded(state) == []
    assert len(state.telegram.sent) == 12
    set_mode(Paths(root=ws), quiet=True)
    queue(ws, wake(6), wake(7, kind="done"))
    assert loaded(state) == ["e7"]  # held back by quiet, so still needed


def test_a_chat_that_joins_later_still_gets_released_notices(ws, monkeypatch):
    queue(ws, wake(0), wake(1))
    state, telegram = make_state(1), Telegram()
    pusher = crew_push.CrewPusher(state, telegram)
    reads = []
    real_open = Path.open

    def spy(self, *args, **kwargs):
        if self.name == "wake_queue.jsonl" and args == ("rb",):
            reads.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)

    async def main():
        await pusher.poll()
        assert pusher.workspaces[ws].events == {}
        state.subscribers.add(2)
        queue(ws, wake(2))
        reads.clear()
        await pusher.poll()
        assert len(reads) == 1, "one read of the queue per poll, also for a late chat"
        await pusher.poll()

    asyncio.run(main())
    heads = [(chat, text.split(": ")[1]) for chat, text in telegram.sent]
    assert [h for h in heads if h[0] == 1] == [(1, "t0"), (1, "t1"), (1, "t2")]
    assert [h for h in heads if h[0] == 2] == [(2, "t0"), (2, "t1"), (2, "t2")]
    assert pusher.workspaces[ws].events == {}


def test_receipts_outlive_a_released_notice_that_is_still_queued(ws, monkeypatch):
    monkeypatch.setattr(crew_push, "SEEN_PER_CHAT", 1)
    queue(ws, *[wake(n) for n in range(6)])
    state = make_state(1)
    state.telegram = Telegram()
    assert loaded(state) == []
    assert loaded(state) == []  # a restarted bot
    assert len(state.telegram.sent) == 6
