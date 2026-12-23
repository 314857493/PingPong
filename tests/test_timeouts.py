"""Drive reply deadlines with timed protocol events, without sleeping for minutes."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import Adapter
from adapters.agy import AgyReply
from adapters.codex import CodexReply
from adapters.dsh import DshReply
from agents import Invocation, exchange
from cli_output import MessagesReply
from errors import UnsupportedSessionSettings
from registry import Agent


def step(kind="tool", index=1, state="ACTIVE", **extra):
    return {"event": "step_update", "step_update": {
        "step_type": kind, "step_index": index, "state": state, **extra}}


class ReplyTimeout(unittest.TestCase):
    def timed_reply(self, *events, reply=None):
        # One input line per wake-up. The simulated CLI keeps its pipes open
        # until the next event or deadline, just like a stalled real process.
        pending = iter(events)
        process = Mock(args=["test"])
        process.stdin.closed = True
        self.drafts = []
        reply = reply or AgyReply("", lambda text, _: self.drafts.append(text))
        with patch("agents.time") as clock, patch("agents.os.set_blocking"), \
                patch("agents.os.read") as read, patch("agents.selectors.DefaultSelector") as selector:
            clock.monotonic.return_value = 0
            pipes = selector.return_value.__enter__.return_value
            pipes.get_map.return_value = True

            def select(remaining):
                deadline = clock.monotonic.return_value + remaining
                at, line = next(pending, (deadline, None))
                if at >= deadline:
                    clock.monotonic.return_value = deadline
                    return []
                clock.monotonic.return_value = at
                pipe = process.stdout
                if isinstance(line, bytes):
                    pipe = process.stderr
                    read.return_value = line
                else:
                    read.return_value = (json.dumps(line) + "\n").encode()
                    if line.get("event") == "result" or line.get("type") == "result":
                        pipes.get_map.return_value = False
                return [(SimpleNamespace(fileobj=pipe, fd=1), 1)]

            pipes.select.side_effect = select
            return exchange(process, reply, 300, allow_extension=True)[0]

    def test_recent_progress_finishes_after_original_deadline_without_leaking_tool_text(self):
        result = {"event": "result", "result": {"status": "SUCCESS", "response": "完成"}}
        for event, drafts in ((step(tool_info={"name": "read_file"}), []),
                              (step("agent_response", text_delta="草稿"), ["草稿"])):
            with self.subTest(event=event):
                self.assertEqual(self.timed_reply((240, event), (310, result)), "完成")
                self.assertEqual(self.drafts, drafts)

    def test_recent_tool_completion_counts_once_and_cannot_keep_a_cli_alive_forever(self):
        with self.assertRaises(subprocess.TimeoutExpired) as error:
            self.timed_reply((10, step()), (299, step(state="DONE")), (350, step(index=2)),
                             (410, step("agent_response", text_delta="草稿")))
        self.assertEqual(error.exception.timeout, 420)

    def test_agy_parallel_tools_finish_independently_and_only_once(self):
        events = [(10, step(index=1)), (11, step(index=2)), (13, step(index=2, state="DONE"))]
        result = {"event": "result", "result": {"status": "SUCCESS", "response": "完成"}}
        self.assertEqual(self.timed_reply(*events, (290, step(index=1, state="DONE")), (310, result)), "完成")

        failed = step(index=1, state="DONE", tool_info={"error": "failed"})
        missing = {"event": "step_update", "step_update": {"step_index": 3, "step_type": "tool"}}
        with self.assertRaises(subprocess.TimeoutExpired) as error:
            self.timed_reply(*events, (200, failed), (270, step(index=1, state="DONE")),
                             (280, step(index=2)), (290, missing))
        self.assertEqual(error.exception.timeout, 300)

    def test_complete_replays_do_not_duplicate_drafts_or_extend_deadlines(self):
        agy = step("agent_response", state="DONE", text_delta="OK")
        msg = {"type": "assistant", "message": {"id": "a", "content": [{"type": "text", "text": "OK"}]}}
        for protocol, event in ((AgyReply, agy), (MessagesReply, msg)):
            reply = protocol("", Mock())
            with self.subTest(protocol=protocol), self.assertRaises(subprocess.TimeoutExpired) as error:
                self.timed_reply((5, event), (280, event), reply=reply)
            self.assertEqual(error.exception.timeout, 300)
            self.assertEqual(reply.draft, "OK")

    def test_same_text_is_valid_in_distinct_blocks_and_streamed_deltas(self):
        reply = AgyReply("", Mock())
        for state in ("ACTIVE", "ACTIVE", "DONE", "DONE"):
            reply.handle(step("agent_response", state=state, text_delta="哈"))
        self.assertEqual(reply.draft, "哈哈哈")
        reply = MessagesReply("", Mock())
        block = {"type": "text", "text": "好"}
        for key in ("a", "a", "b"):
            reply.handle({"type": "assistant", "message": {"id": key, "content": [block, block]}})
        self.assertEqual(reply.draft, "好好好好")
        delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "呀"}}
        for _ in range(2):
            reply.handle({"type": "stream_event", "event": delta})
        self.assertEqual(reply.draft, "呀呀")

    def test_messages_stream_and_complete_tool_blocks_share_one_activity_pair(self):
        for name in ("Read", "Glob", "Grep"):
            progress = Mock()
            reply = MessagesReply("", progress)
            block = {"type": "tool_use", "id": "a", "name": name, "input": {"path": "private"}}
            start = {"type": "stream_event", "event": {"type": "content_block_start", "content_block": block}}
            replay = {"type": "assistant", "message": {"content": [block]}}
            done = {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "private"}]}}
            result = {"type": "result", "result": "完成"}
            with self.subTest(name=name):
                self.assertEqual(self.timed_reply((5, start), (10, replay), (270, done), (280, done),
                                                  (320, result), reply=reply), "完成")
                self.assertEqual(reply.activity_count, 2)
                progress.assert_not_called()

    def test_messages_replayed_failed_and_nested_tools_do_not_extend(self):
        progress = Mock()
        reply = MessagesReply("", progress)
        tool = {"type": "tool_use", "id": "a", "name": "Read"}
        result = {"type": "tool_result", "tool_use_id": "a"}
        first = {"type": "assistant", "message": {"content": [tool]}}
        other = {"type": "assistant", "message": {"content": [
            {**tool, "id": "b", "name": "Bash"}, {**tool, "id": ""}, {**tool, "id": []}]}}
        subagent = {"type": "assistant", "parent_tool_use_id": "parent",
                    "message": {"content": [{**tool, "id": "child"}]}}
        failed = {"type": "user", "message": {"content": [{**result, "is_error": True}, result]}}
        with self.assertRaises(subprocess.TimeoutExpired) as error:
            self.timed_reply((5, first), (250, first), (260, other), (270, subagent), (290, failed), reply=reply)
        self.assertEqual(error.exception.timeout, 300)
        self.assertEqual(reply.activity_count, 1)
        progress.assert_not_called()

    def test_codex_tracks_classified_readonly_commands_only_for_the_active_turn(self):
        progress = Mock()
        reply = CodexReply("review", ".", progress)
        reply.thread_id, reply.turn_id = "thread", "turn"

        def emit(phase, key, thread="thread", turn="turn", **extra):
            item = {"type": "commandExecution", "id": key, "status": "inProgress" if phase == "started" else "completed",
                    "commandActions": [{"type": "read"}, {"type": "search"}, {"type": "listFiles"}],
                    "aggregatedOutput": "private", **extra}
            reply.handle({"method": "item/" + phase, "params": {"threadId": thread, "turnId": turn, "item": item}})

        emit("started", "mismatched", thread="other")
        emit("started", "mismatched", turn="other")
        emit("started", "unknown", commandActions=[{"type": "read"}, {"type": "unknown"}])
        emit("completed", "orphan")
        self.assertEqual(reply.activity_count, 0)
        for _ in range(2):
            emit("started", "accepted")
            emit("completed", "accepted", exitCode=0)
            emit("started", "denied")
            emit("completed", "denied", status="declined")
            emit("started", "failed")
            emit("completed", "failed", exitCode=1)
        self.assertEqual(reply.activity_count, 4)
        progress.assert_not_called()

    def test_dsh_uses_call_id_and_successful_session_tool_results(self):
        progress = Mock()
        reply = DshReply("", progress)
        start = {"type": "tool_call", "tool": "read", "callId": "a"}
        done = {"type": "tool_result", "callId": "a", "status": "completed", "result": "private"}
        reply.handle(start)
        reply.handle({"type": "session", "sessionId": "main"})
        reply.handle({**start, "sessionId": "child"})
        reply.handle({**start, "tool": "shell"})
        reply.handle({**start, "callId": None})
        reply.handle(done)
        self.assertEqual(reply.activity_count, 0)
        for event in [start, start, done, done, {**start, "callId": "b", "tool": "grep"},
                      {**done, "callId": "b", "status": "error"}, {**done, "callId": "b"}]:
            reply.handle(event)
        self.assertEqual(reply.activity_count, 3)
        progress.assert_not_called()

    def test_idle_process_and_repeated_or_invalid_events_do_not_extend(self):
        for events in ([], [(239, step()), (250, step()), (261, {"event": "init"}),
                            (270, step("agent_response", text_delta="  ")),
                            (280, step(index=2, tool_info={"error": "failed"})),
                            (288, step(index=3, state="FAILED")), (299, b"log noise")]):
            with self.subTest(events=events), self.assertRaises(subprocess.TimeoutExpired) as error:
                self.timed_reply(*events)
            self.assertEqual(error.exception.timeout, 300)

    def test_short_budgets_and_retries_never_receive_an_extra_extension(self):
        class Stub(Adapter):
            prepare_legacy = Adapter.prepare

        agent = Agent("demo", "demo", ("/bin/sh", "-c", "exit 0"), Stub())
        ok = ("完成", "", "")
        replies = [UnsupportedSessionSettings("old CLI"), ok, ok, ok]
        with patch("agents.exchange", side_effect=replies) as run, patch("agents.time") as clock:
            clock.monotonic.side_effect = [0, 10, 20, 30]
            for limit, text_only in ((300, False), (300, True), (5, False)):
                inv = Invocation({"demo": agent}, timeout=limit)
                self.assertEqual(inv.run("demo", "test", ".", text_only=text_only), "完成")
        self.assertEqual([(call.args[2], call.kwargs["allow_extension"]) for call in run.call_args_list],
                         [(300, True), (290, False), (300, False), (5, False)])

    def test_failure_distinguishes_stalls_from_exhausted_extension(self):
        for limit, expected in ((300, "未检测到"), (420, "已延长至 7 分钟")):
            inv = Invocation({"demo": Agent("demo", "demo", ("/bin/sh", "-c", "exit 0"))})
            with self.subTest(limit=limit), patch("agents.exchange", side_effect=subprocess.TimeoutExpired([], limit)):
                with self.assertRaisesRegex(RuntimeError, expected):
                    inv.run("demo", "test", ".")
                self.assertTrue(inv.cancelled)
