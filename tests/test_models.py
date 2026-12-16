"""Keep the model attached to the final reply, not to the registered client."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents import Invocation
from adapters import adapter_for
from adapters.agy import AgyReply
from adapters.codex import CodexReply
from adapters.dsh import DshReply
from cli_output import MessagesReply, ReplyStream
from registry import Agent


def stream(*events):
    return "\n".join(json.dumps(event) for event in events)


def registered_command(key, command):
    adapter = adapter_for(key, command)
    args, stream = adapter.prepare(command, "问题", "/tmp", lambda *_: None)
    return type(stream), args


def parse_reply(protocol, stdout, stderr):
    reply = protocol("", lambda *_: None)
    reply.feed(stdout, eof=True)
    return reply.result(stderr)


class ModelMetadata(unittest.TestCase):
    def test_codex_streams_only_current_reply_and_reads_thread_model(self):
        seen = []
        reply = CodexReply("问题", "/tmp", lambda *args: seen.append(args))
        reply.feed(stream({"id": 1, "result": {}},
                          {"id": 2, "result": {"thread": {"id": "t"}, "model": "chosen-model"}},
                          {"id": 3, "result": {"turn": {"id": "r"}}}) + "\n")
        init, ready, thread, turn = map(json.loads, reply.outgoing.splitlines())
        self.assertEqual([r["method"] for r in [init, ready, thread, turn]],
                         ["initialize", "initialized", "thread/start", "turn/start"])
        self.assertEqual(thread["params"], {"cwd": "/tmp", "sandbox": "read-only",
                                            "ephemeral": True, "approvalPolicy": "never"})
        self.assertNotIn("model", turn["params"])

        def emit(method, **kwargs):
            params = {"threadId": "t", "turnId": "r", **kwargs}
            reply.feed(stream({"method": method, "params": params}) + "\n")

        emit("item/started", item={"type": "agentMessage", "id": "c", "phase": "commentary"})
        emit("item/agentMessage/delta", itemId="c", delta="不显示")
        emit("item/started", item={"type": "agentMessage", "id": "m"})
        emit("item/agentMessage/delta", itemId="m", delta="其他会话", threadId="other")
        emit("item/agentMessage/delta", itemId="m", delta="答")
        emit("item/agentMessage/delta", itemId="m", delta="复")
        emit("item/completed", item={"type": "agentMessage", "id": "m", "text": "答复"})
        self.assertEqual(seen, [("答", "chosen-model"), ("答复", "chosen-model")])
        self.assertFalse(reply.answer)
        emit("turn/completed", turn={"id": "r", "status": "completed"})
        self.assertEqual(reply.result(""), ("答复", "chosen-model", ""))
        self.assertFalse(reply.interactive)

    def test_claude_and_cursor_read_last_main_assistant_not_tool_or_subagent(self):
        for actor, command, fmt in (
            ("cc", ["/usr/bin/claude", "--print", "--output-format", "text", "--tools", "Read"], "stream-json"),
            ("cursor", ["cursor-agent", "--no-subagents", "-p"], "streaming-messages-json"),
        ):
            protocol, args = registered_command(actor, command)
            self.assertEqual(args.count("--output-format"), 1)
            self.assertEqual(args.count("--include-partial-messages"), 1)
            self.assertEqual(args[args.index("--output-format") + 1], fmt)
            self.assertEqual("--verbose" in args, actor == "cc")
            self.assertIn("--tools" if actor == "cc" else "--no-subagents", args)
            raw = stream({"type": "system", "subtype": "init", "model": "initial"},
                         {"type": "assistant", "message": {"model": "early"}},
                         {"type": "assistant", "message": {"model": "final"}},
                         {"type": "assistant", "parent_tool_use_id": "task", "message": {"model": "other"}},
                         {"type": "result", "subtype": "success", "result": "答复",
                          "modelUsage": {"early": {}, "final": {}, "other": {}}})
            self.assertEqual(parse_reply(protocol, raw, ""), ("答复", "final", ""))

    def test_usage_without_unique_model_and_structured_error(self):
        event = {"type": "result", "result": "答复", "modelUsage": {"one": {}}}
        self.assertEqual(parse_reply(MessagesReply, stream(event), "")[1], "one")
        event["modelUsage"]["two"] = {}
        self.assertEqual(parse_reply(MessagesReply, stream(event), "")[1], "")
        event.update(is_error=True, result="请求失败")
        self.assertEqual(parse_reply(MessagesReply, stream(event), "")[::2], ("", "请求失败"))

    def test_partial_json_lines_show_only_text_once_and_require_a_result(self):
        seen = []
        reply = MessagesReply("", lambda *args: seen.append(args))
        delta = {"type": "stream_event", "event": {"type": "content_block_delta",
                                                  "delta": {"type": "text_delta", "text": "你好"}}}
        raw = stream({"type": "stream_event", "event": {"type": "message_start", "message": {"model": "m"}}},
                     {"type": "stream_event", "event": {"type": "content_block_delta",
                                                        "delta": {"type": "thinking_delta", "thinking": "hidden"}}},
                     {**delta, "parent_tool_use_id": "tool"}, delta,
                     {"type": "assistant", "message": {"content": [{"type": "text", "text": "你好"}]}})
        for char in raw + "\n":
            reply.feed(char)
        self.assertEqual(seen, [("你好", "m")])
        self.assertFalse(reply.result("")[0])
        reply.feed(stream({"type": "result", "is_error": True, "result": "中断"}), eof=True)
        self.assertEqual(reply.result(""), ("", "m", "中断"))

    def test_agy_steps_and_dsh_committed_text_hide_tool_activity(self):
        seen = []
        reply = AgyReply("", lambda text, _: seen.append(text))
        for index, step, text in [(1, "agent_response", "我"), (1, "agent_response", "看看"),
                                  (2, "tool_call", "隐藏"), (3, "agent_response", "新结论")]:
            reply.feed(stream({"event": "step_update", "step_update": {
                "step_index": index, "step_type": step, "text_delta": text}}) + "\n")
        self.assertEqual(seen, ["我", "我看看", "新结论"])
        self.assertFalse(reply.answer)
        seen.clear()
        reply = DshReply("", lambda text, _: seen.append(text))
        reply.feed(stream({"type": "thinking", "text": "隐藏"}, {"type": "tool_result", "text": "隐藏"},
                          {"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"},
                          {"type": "final", "text": "最终正文"}), eof=True)
        self.assertEqual(seen, ["第一段", "第一段第二段"])
        self.assertEqual(reply.answer, "最终正文")

    def test_large_stdin_and_stderr_do_not_block_split_utf8_output(self):
        script = """
import os, sys, time
sys.stderr.write("x" * 200000)
sys.stderr.flush()
assert len(sys.stdin.read()) == 200001
data = "答复".encode()
os.write(1, data[:4])
while not os.path.exists("received"):
    time.sleep(.01)
os.write(1, data[4:])
"""
        with tempfile.TemporaryDirectory() as tmp:
            inv = Invocation({"demo": Agent("demo", "Test", (sys.executable, "-c", script))}, timeout=4)
            seen = []
            def receive(text, model):
                seen.append(text)
                (Path(tmp) / "received").touch()
            inv.progress = receive
            self.assertEqual(inv.run("demo", "问" * 200000, tmp), "答复")
            self.assertEqual(seen, ["答", "答复"])

    def test_agy_distinguishes_reported_and_selected_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "agy"
            cli.write_text("""#!/bin/sh
if [ "$1" = "-p" ] && [ "$2" = "/model" ]; then
    echo '{"command":{"name":"model","data":{"id":"selected-model"}}}'
else
    echo '{"event":"result","result":{"status":"SUCCESS","response":"答复"}}'
fi
""")
            cli.chmod(0o700)
            inv = Invocation({"agy": Agent.from_command("agy", "agy", (str(cli),))})
            self.assertEqual(inv.run("agy", "问题", tmp), "答复")
            self.assertEqual((inv.model, inv.model_source), ("selected-model", "selection"))
        raw = stream({"event": "init", "init": {"model": "previous"}},
                     {"event": "result", "result": {"status": "SUCCESS", "response": "答复", "model": "actual"}})
        self.assertEqual(parse_reply(AgyReply, raw, ""), ("答复", "actual", ""))

    def test_dsh_reads_its_own_committed_message_and_tolerates_missing_session(self):
        session = "session-e614952b-a20e-4b89-b313-80998c7aafc4"
        for command in (["dsh"], ["/app/node", "/app/dsh/lib/bin.js"]):
            protocol, args = registered_command("dsh", command + ["headless", "--patch", "config.yml", "-"])
            self.assertEqual(args[len(command):len(command)+2], ["headless", "--patch"])
            adapter = Path(args[len(command)+2])
            self.assertTrue(adapter.is_file())
            self.assertTrue(adapter.with_suffix(".mjs").is_file())
            self.assertEqual(args[-4:], ["--patch", "config.yml", "--json", "-"])
        raw = stream({"type": "thinking", "text": "不应显示"},
                     {"type": "final", "sessionId": session, "text": "最终答复"})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DSH_HOME=tmp):
            self.assertEqual(parse_reply(protocol, raw, ""), ("最终答复", "", ""))
            path = Path(tmp) / "sessions" / "project" / session
            path.mkdir(parents=True)
            (path / "session.v4.jsonl").write_text(stream(
                {"type": "assistant/message", "data": {"message": {"source": {"model": "deepseek-example"}}}},
                {"type": "tool/result", "data": {"model": "side-model"}}))
            self.assertEqual(parse_reply(protocol, raw, ""), ("最终答复", "deepseek-example", ""))

    def test_dsh_live_text_ignores_other_sessions_and_replaces_retried_attempts(self):
        seen = []
        reply = DshReply("", lambda text, _: seen.append(text))
        delta = {"type": "pingpong_delta", "sessionId": "main", "attemptId": "one"}
        reply.feed(stream({"type": "session", "sessionId": "main"},
                          {**delta, "sessionId": "child", "text": "隐藏"},
                          {**delta, "text": "重试前"},
                          {**delta, "attemptId": "two", "text": "答"},
                          {**delta, "attemptId": "two", "text": "复"},
                          {"type": "text", "text": "答复"},
                          {"type": "final", "reason": {"kind": "completed"}, "text": "答复"}), eof=True)
        self.assertEqual(seen, ["重试前", "答", "答复"])
        self.assertEqual(reply.answer, "答复")
        failure = {"type": "final", "reason": {"kind": "error", "error": {"message": "请求失败"}}, "text": "草稿"}
        self.assertEqual(parse_reply(DshReply, stream(failure), ""), ("", "", "请求失败"))
        self.assertEqual(parse_reply(DshReply, stream({"type": "error", "message": "参数错误"}), "")[2], "参数错误")

    def test_unrelated_programs_stay_plain_even_when_their_output_is_json(self):
        args = ["/bin/cat"]
        self.assertEqual(registered_command("cc", args), (ReplyStream, args))
        raw = '{"type":"result","result":"hi","model":"demo"}'
        self.assertEqual(parse_reply(ReplyStream, raw, ""), (raw, "", ""))
