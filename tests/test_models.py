"""Keep the model attached to the final reply, not to the registered client."""
import json
import os
import select
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents import Invocation, ModelQuery
from adapters import Adapter, Capabilities, adapter_for
from adapters.agy import AgyReply
from adapters.codex import CodexReply
from adapters.dsh import DshReply, dsh_model
from cli_output import MessagesReply, ReplyStream
from registry import Agent
import errors


DENIAL = ('jetski: no output produced — a tool required the "command" permission that '
          'headless mode cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow')
SESSION = "session-e614952b-a20e-4b89-b313-80998c7aafc4"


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
    def test_explicit_denials_outweigh_success_without_inspecting_tool_or_reply_content(self):
        reply = MessagesReply("", lambda *_: None)
        reply.handle({"type": "system", "subtype": "permission_denied", "tool_name": "Bash"})
        reply.handle({"type": "result", "result": "已完成部分", "permission_denials": [
            {"tool_name": "Grep", "tool_use_id": "g"}, {"tool_name": "Bash", "tool_use_id": "b"}]})
        self.assertEqual(reply.permission_denied, "read_file")
        self.assertEqual(reply.result("")[0], "已完成部分")
        for event in ({"type": "user", "message": {"content": [
                          {"type": "tool_result", "is_error": True, "content": "permission denied"}]}},
                      {"type": "system", "subtype": "permission_denied", "parent_tool_use_id": "nested",
                       "tool_name": "Read"}):
            reply = MessagesReply("", lambda *_: None)
            reply.handle(event)
            reply.handle({"type": "result", "result": "permission denied", "permission_denials": []})
            self.assertFalse(reply.permission_denied)

    def test_unrelated_command_or_tool_failures_do_not_imply_permission_denial(self):
        codex = CodexReply("", ".", lambda *_: None)
        codex.thread_id, codex.turn_id = "t", "r"
        for turn, status in (("other", "declined"), ("r", "failed")):
            codex.handle({"method": "item/completed", "params": {"threadId": "t", "turnId": turn, "item": {
                "type": "commandExecution", "id": turn, "status": status, "commandActions": [{"type": "read"}],
                "aggregatedOutput": "permission denied"}}})
        self.assertFalse(codex.permission_denied)
        dsh = DshReply("", lambda *_: None)
        dsh.handle({"type": "session", "sessionId": "s"})
        dsh.handle({"type": "tool_call", "tool": "read", "callId": "a"})
        for session, code in (("other", "FS_PERMISSION_DENIED"), ("s", "FS_NOT_FOUND")):
            dsh.handle({"type": "tool_result", "sessionId": session, "callId": "a", "status": "error",
                        "result": "FS_PERMISSION_DENIED", "error": {"code": code}})
        self.assertFalse(dsh.permission_denied)

    def test_only_protocol_terminal_events_signal_completion(self):
        codex = CodexReply("", ".", lambda *_: None)
        codex.thread_id, codex.turn_id = "t", "r"
        for reply, draft, final in (
            (codex, {"method": "item/completed", "params": {
                "threadId": "t", "turnId": "r", "item": {"type": "agentMessage", "text": "答复"}}},
             {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "r", "status": "completed"}}}),
            (DshReply("", lambda *_: None), {"type": "text", "text": "答复"}, {"type": "final", "text": "答复"}),
            (MessagesReply("", lambda *_: None), {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "答复"}]}}, {"type": "result", "result": "答复"}),
            (AgyReply("", lambda *_: None), {"event": "step_update", "step_update": {
                "step_type": "agent_response", "state": "DONE", "text_delta": "答复"}},
             {"event": "result", "result": {"status": "SUCCESS", "response": "答复"}}),
        ):
            with self.subTest(adapter=type(reply).__name__):
                reply.handle(draft)
                self.assertFalse(reply.terminal)
                self.assertIsNone(reply.succeeded)
                reply.handle(final)
                self.assertTrue(reply.terminal)
                self.assertTrue(reply.succeeded)
                self.assertEqual(reply.result("")[0], "答复")

    def test_failed_protocol_events_end_the_stream_even_without_a_reason(self):
        codex = CodexReply("", ".", lambda *_: None)
        codex.thread_id, codex.turn_id = "t", "r"
        for reply, event in (
            (codex, {"method": "turn/completed", "params": {
                "threadId": "t", "turn": {"id": "r", "status": "interrupted"}}}),
            (DshReply("", lambda *_: None), {"type": "final", "reason": {"kind": "error"}}),
            (MessagesReply("", lambda *_: None), {"type": "result", "is_error": True}),
            (AgyReply("", lambda *_: None), {"event": "result", "result": {"status": "FAILED"}}),
        ):
            with self.subTest(adapter=type(reply).__name__):
                reply.handle(event)
                self.assertTrue(reply.terminal)
                self.assertIs(reply.succeeded, False)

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
            # Parsing the stream must not block on the optional session log.
            self.assertEqual(parse_reply(protocol, raw, ""), ("最终答复", "", ""))
            cli = Path(tmp) / "dsh"
            cli.write_text(f"#!/bin/sh\necho '{raw}'\n")
            cli.chmod(0o700)
            inv = Invocation({"dsh": Agent.from_command("dsh", "DSH", (str(cli),))})
            self.assertEqual(inv.run("dsh", "test", tmp), "最终答复")
            self.assertEqual((inv.model, inv.model_source), ("deepseek-example", "runtime"))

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


class ModelLookupLifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, DSH_HOME=temp.name, HOME=temp.name, PATH=temp.name + os.pathsep + os.defpath)
        env.start()
        self.addCleanup(env.stop)

    def script(self, name, source):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + source + "\n")
        path.chmod(0o700)
        return str(path)

    def agy(self, command, probe="exit 0", timeout=3):
        path = self.script("agy", f'if [ "$1" = "-p" ]; then\n{probe}\nexit\nfi\n' + command)
        return Invocation({"agy": Agent.from_command("agy", "agy", (path,))}, timeout=timeout)

    def test_agy_uses_explicit_settings_with_slash_expansion_off(self):
        args, reply = adapter_for("agy", ["agy"]).prepare(["agy"], "问题", self.root, lambda *_: None)
        self.assertNotIn("--mode", args)
        self.assertIn("--disable-slash-commands", args)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(settings["agentMode"], "")
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        self.assertNotIn("allow", settings["permissions"])
        self.assertIn("--sandbox", args)
        prompt = json.loads(reply.outgoing)["message"]["content"]
        self.assertIn("不调用工具", prompt)
        self.assertIn("只读", prompt)
        self.assertTrue(prompt.endswith("问题"))

    def test_agy_only_grants_the_current_input_directory_and_manifest(self):
        adapter = adapter_for("agy", ["agy"])
        def rules(prepare, path):
            args, _ = prepare(["agy"], "问题", path, lambda *_: None)
            return json.loads(args[args.index("--settings") + 1])["permissions"]

        for name in ("资料 A", "资料 B"):
            root = (self.root / name).resolve()
            permissions = rules(adapter.prepare_files, root)
            self.assertEqual(permissions["allow"], [f"read_file({root / 'in'})", f"read_file({root / 'manifest.json'})"])
            self.assertCountEqual(permissions["deny"], ["command(*)", "write_file(*)"])
            self.assertNotIn("allow", rules(adapter.prepare_text, root))
            self.assertNotIn("allow", rules(adapter.prepare, root))
        self.assertNotIn("allow", rules(adapter.prepare_files, self.root / "project(*)"))

    def test_agy_preserves_user_rules_and_unreadable_configuration(self):
        profile = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        profile.parent.mkdir(parents=True)
        adapter = adapter_for("agy", ["agy"])
        for content in ('{"permissions":{"ask":["read_file(*)"],"deny":["command(*)"]}}',
                        '{"permissions":{"deny":["read_file(/private/demo)"]}}', 'not JSON'):
            profile.write_text(content)
            args, _ = adapter.prepare_files(["agy"], "问题", self.root, lambda *_: None)
            self.assertNotIn("permissions", json.loads(args[args.index("--settings") + 1]))
            self.assertEqual(profile.read_text(), content)

    def test_agy_only_falls_back_to_old_arguments_on_unsupported_flag_before_start(self):
        failed = 'echo "flag provided but not defined: -settings" >&2\nexit 2'
        inv = self.agy('echo "$1" >> attempts\nif [ "$1" = "--settings" ]; then\n' + failed +
                       "\nfi\n" + """echo '{"event":"result","result":{"status":"SUCCESS","response":"成功"}}'""")
        inv.input_file_ids = [1]
        self.assertEqual(inv.run("agy", "问题", self.root), "成功")
        self.assertEqual((self.root / "attempts").read_text().splitlines(), ["--settings", "--mode"])
        for prefix in ("""echo '{"event":"init","init":{}}'\n""", ""):
            failure = failed if prefix else 'echo "permission denied" >&2\nexit 1'
            inv = self.agy("echo attempted >> blocked\n" + prefix + failure)
            with self.assertRaises(RuntimeError):
                inv.run("agy", "问题", self.root)
        self.assertEqual(len((self.root / "blocked").read_text().splitlines()), 2)

    def dsh(self, timeout=3):
        log = self.root / "sessions" / "project" / SESSION / "session.v4.jsonl.zstd"
        log.parent.mkdir(parents=True)
        log.touch()
        event = stream({"type": "final", "text": "完整回答", "sessionId": SESSION})
        path = self.script("dsh", f"echo '{event}'")
        return Invocation({"dsh": Agent.from_command("dsh", "DSH", (path,))}, timeout=timeout)

    def test_dsh_slow_decompression_cannot_expire_a_completed_answer(self):
        inv = self.dsh(timeout=5)
        started, release = threading.Event(), threading.Event()
        result = ModelQuery.result

        def decompress(query, command, timeout, **kwargs):
            started.set()
            release.wait(10)
            return b""

        def after_start(query):
            self.assertTrue(started.wait(5))
            return result(query)

        # Start the assertion clock only once metadata lookup is blocked.
        with patch.object(ModelQuery, "read", decompress), patch.object(ModelQuery, "result", after_start), \
                ThreadPoolExecutor(1) as pool:
            task = pool.submit(inv.run, "dsh", "test", self.root)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(task.result(timeout=2), "完整回答")
            finally:
                release.set()
        self.assertEqual((inv.model, inv.model_source), ("", ""))

    def test_dsh_log_lookup_skips_special_files_and_symlinks(self):
        folder = self.root / "sessions" / "project" / SESSION
        folder.mkdir(parents=True)
        target = self.root / "elsewhere"
        target.write_text(stream({"type": "assistant/message", "data": {"message": {
            "source": {"model": "not-the-session"}}}}))
        read = Mock(return_value=b"")
        fifo = folder / "session.v4.jsonl"
        os.mkfifo(fifo)
        # Keep a writer open while testing. Closing it also releases a buggy
        # blocking reader on failure so the test suite never hangs.
        with ThreadPoolExecutor(1) as pool, os.fdopen(os.open(fifo, os.O_RDWR | os.O_NONBLOCK), "rb"):
            self.assertEqual(pool.submit(dsh_model, SESSION, read).result(timeout=2), "")
        (folder / "session.v5.jsonl").symlink_to(target)
        self.assertEqual(dsh_model(SESSION, read), "")
        (folder / "session.v6.jsonl.zstd").symlink_to(target)
        self.assertEqual(dsh_model(SESSION, read), "")
        read.assert_not_called()

    def test_dsh_decompressor_receives_the_checked_log_as_stdin(self):
        def probe(command, timeout, *, stdin):
            self.assertEqual(command, ["zstd", "-qdc"])
            self.assertEqual(stdin.read(), b"compressed")
            return stream({"type": "assistant/message", "data": {"message": {
                "source": {"model": "verified"}}}}).encode()

        folder = self.root / "sessions" / "project" / SESSION
        folder.mkdir(parents=True)
        (folder / "session.v4.jsonl.zstd").write_bytes(b"compressed")
        self.assertEqual(dsh_model(SESSION, probe), "verified")

    def test_cancel_does_not_wait_for_a_detached_pipe_holder(self):
        gate = self.root / "gate"
        ready = self.root / "ready"
        os.mkfifo(gate)
        os.mkfifo(ready)
        # The helper is in a separate session. It keeps both output streams
        # open until the test releases the FIFO or its own safety timer fires.
        holder = """import os, select
gate = os.open('gate', os.O_RDONLY | os.O_NONBLOCK)
os.write(os.open('ready', os.O_WRONLY | os.O_NONBLOCK), b'x')
select.select([gate], [], [], 10)
"""
        cli = f"""import subprocess, sys
subprocess.run([sys.executable, '-c', {holder!r}], start_new_session=True)
"""
        command = (sys.executable, "-c", cli)
        for metadata in (False, True):
            with self.subTest(metadata=metadata), ThreadPoolExecutor(1) as pool, \
                    os.fdopen(os.open(gate, os.O_RDWR | os.O_NONBLOCK), "rb"), \
                    os.fdopen(os.open(ready, os.O_RDWR | os.O_NONBLOCK), "rb") as signal:
                if metadata:
                    job = ModelQuery(self.root, dict(os.environ))
                    task = pool.submit(job.read, command, 12)
                else:
                    job = Invocation({"demo": Agent("demo", "Demo", command)}, timeout=12)
                    task = pool.submit(job.run, "demo", "test", self.root)
                try:
                    self.assertTrue(select.select([signal], [], [], 5)[0])
                    self.assertEqual(signal.read(1), b"x")
                    job.cancel()
                    with self.assertRaisesRegex(RuntimeError, "已停止"):
                        task.result(timeout=2)
                finally:
                    job.cancel()

    def test_completed_cli_does_not_wait_for_inherited_pipes_and_keeps_trailing_diagnostics(self):
        gate = self.root / "release"
        os.mkfifo(gate)
        holder = """import os, select
select.select([os.open('release', os.O_RDONLY | os.O_NONBLOCK)], [], [], 8)
"""
        reply = stream({"event": "result", "result": {"status": "SUCCESS", "response": "答复", "model": "m"}})
        path = self.root / "agy"
        path.write_text("#!" + sys.executable + "\n" + f"""import sys, subprocess
if '/model' in sys.argv: sys.exit(0)
input()
subprocess.Popen([sys.executable, '-c', {holder!r}], start_new_session=True)
print({reply!r}, flush=True)
print({DENIAL!r}, file=sys.stderr)
""")
        path.chmod(0o700)
        inv = Invocation({"agy": Agent.from_command("agy", "agy", (str(path),))}, timeout=5)
        with ThreadPoolExecutor(1) as pool, os.fdopen(os.open(gate, os.O_RDWR | os.O_NONBLOCK), "rb"):
            task = pool.submit(inv.run, "agy", "test", self.root)
            try:
                self.assertEqual(task.result(timeout=2), "答复")
                self.assertEqual(inv.input_notice["denied"], "command")
            finally:
                if not task.done():
                    inv.cancel()

    def test_no_early_success_before_exit_or_before_plain_command_finishes(self):
        inv = self.agy("""echo '{"event":"result","result":{"status":"SUCCESS","response":"答复"}}'
sleep .3
echo "late failure" >&2
exit 1""")
        with self.assertRaisesRegex(RuntimeError, "late failure"):
            inv.run("agy", "test", self.root)
        late = "import time; time.sleep(.4); print('tail')"
        launcher = f"""import subprocess, sys
print("head", flush=True)
subprocess.Popen([sys.executable, "-c", {late!r}], start_new_session=True)
"""
        plain = Invocation({"demo": Agent("demo", "Demo", (sys.executable, "-c", launcher))}, timeout=4)
        self.assertEqual(plain.run("demo", "test", self.root), "head\ntail")

    def test_cancel_after_terminal_result_before_process_exit(self):
        inv = self.agy("""echo '{"event":"result","result":{"status":"SUCCESS","response":"旧答复"}}'
exec sleep 10""", timeout=5)
        parsed = threading.Event()
        finish = AgyReply.finish

        def signal(reply, *args, **kwargs):
            finish(reply, *args, **kwargs)
            parsed.set()

        with patch.object(AgyReply, "finish", signal), ThreadPoolExecutor(1) as pool:
            task = pool.submit(inv.run, "agy", "test", self.root)
            try:
                self.assertTrue(parsed.wait(2))
            finally:
                inv.cancel()
            with self.assertRaisesRegex(RuntimeError, "已停止"):
                task.result(timeout=2)

    def test_file_only_delivery_still_requires_a_successful_structured_result(self):
        for event in ({"event": "result", "result": {"status": "FAILED", "error": "失败"}},
                      {"event": "result", "result": {"status": "FAILED"}},
                      {"event": "step_update", "step_update": {"step_type": "agent_response",
                                                              "text_delta": "草稿", "state": "DONE"}}):
            with self.subTest(event=event):
                inv = self.agy(f"echo '{stream(event)}'")
                inv.allow_file_only = True
                with self.assertRaisesRegex(RuntimeError, "未能答复"):
                    inv.run("agy", "test", self.root)
        success = self.agy("""echo '{"event":"result","result":{"status":"SUCCESS"}}'
echo warning >&2""")
        plain = Invocation({"demo": Agent("demo", "Demo", ("/bin/sh", "-c", "echo warning >&2"))})
        for actor, inv in (("agy", success), ("demo", plain)):
            inv.allow_file_only = True
            self.assertEqual(inv.run(actor, "test", self.root), "")

    def test_unavailable_lookup_pool_does_not_discard_a_completed_answer(self):
        inv = self.dsh()
        with patch("agents.model_queries.submit", side_effect=RuntimeError("pool stopped")):
            self.assertEqual(inv.run("dsh", "test", self.root), "完整回答")
            self.assertEqual((inv.model, inv.model_source), ("", ""))

    def test_custom_selection_keeps_the_original_plugin_arguments(self):
        class Custom(Adapter):
            capabilities = Capabilities(model_reporting=True)
            selection = Mock(return_value="plugin-model")

        inv = Invocation({"custom": Agent("custom", "Custom", ("/bin/echo", "done"), Custom())})
        self.assertEqual(inv.run("custom", "test", self.root), "done")
        binary, workspace, env = Custom.selection.call_args.args
        self.assertEqual((binary, workspace, env["TONGXI_RESPONDER"]), ("/bin/echo", self.root, "1"))
        self.assertEqual((inv.model, inv.model_source), ("plugin-model", "selection"))

    def test_probe_exiting_during_cleanup_is_not_an_error(self):
        query = ModelQuery(self.root, {})
        query.process = Mock(returncode=None, pid=123)
        query.process.wait.return_value = 0
        with patch("agents.os.killpg", side_effect=PermissionError):
            query.cancel()
        query.process.wait.assert_called_once_with(timeout=.05)

    def test_dsh_session_is_not_read_until_success(self):
        self.script("zstd", 'touch "$DSH_HOME/queried"')
        inv = self.dsh()
        with (self.root / "dsh").open("a") as script:
            script.write("exit 1\n")
        with self.assertRaises(RuntimeError):
            inv.run("dsh", "test", self.root)
        self.assertFalse((self.root / "queried").exists())

    def test_queued_selection_is_cancelled_when_response_times_out(self):
        held = threading.Event()
        inv = self.agy("sleep 2", 'touch "$DSH_HOME/queried"', timeout=.2)
        with ThreadPoolExecutor(1) as pool, patch("agents.model_queries", pool):
            pool.submit(held.wait, 2)
            try:
                with self.assertRaisesRegex(RuntimeError, "超时"):
                    inv.run("agy", "test", self.root)
            finally:
                held.set()
        self.assertFalse((self.root / "queried").exists())

    def test_cancellation_cleans_up_probe_and_children(self):
        for key in ("agy", "dsh"):
            with self.subTest(key=key):
                ready = self.root / (key + ".ready")
                os.mkfifo(ready)
                probe = f'sleep 15 &\necho $$ $! > "$DSH_HOME/{ready.name}"\nwait'
                if key == "agy":
                    inv = self.agy("sleep 15", probe, timeout=10)
                else:
                    self.script("zstd", probe)
                    inv = self.dsh(timeout=10)

                # DSH starts its optional lookup only after its main CLI exits.
                # Keep its 0.5s metadata wait from racing the cancellation test.
                stopped = threading.Event()
                result = ModelQuery.result

                def after_stop(query):
                    self.assertTrue(stopped.wait(10))
                    return result(query)

                with os.fdopen(os.open(ready, os.O_RDWR | os.O_NONBLOCK), "rb", buffering=0) as channel, \
                        patch.object(ModelQuery, "result", after_stop), ThreadPoolExecutor(1) as pool:
                    job = pool.submit(inv.run, key, "test", self.root)
                    try:
                        self.assertTrue(select.select([channel], [], [], 8)[0], "probe did not report its children")
                        pids = channel.read(128).split()
                        self.assertEqual(len(pids), 2)
                    finally:
                        inv.cancel()
                        stopped.set()
                    self.assertRaisesRegex(RuntimeError, "已停止", job.result, 3)
                for pid in pids:
                    deadline = time.monotonic() + 2
                    while True:
                        try:
                            os.kill(int(pid), 0)
                        except ProcessLookupError:
                            break
                        if time.monotonic() > deadline:
                            self.fail(f"{key} probe process {pid} still running")
                        time.sleep(.01)

    def test_command_denial_can_be_retried_in_the_same_invocation(self):
        for source in ("stderr", "result", "mixed"):
            error = "no output" if source == "mixed" else {"message": DENIAL}
            body = stream({"event": "result", "result": {"status": "FAILED", "error": error}})
            failure = f"echo '{body}'" if source != "stderr" else ""
            if source != "result":
                failure += f"\necho '{DENIAL}' >&2"
            inv = self.agy(f"""if [ ! -e tried-{source} ]; then
touch tried-{source}
{failure}
exit 1
fi
echo '{{"event":"result","result":{{"status":"SUCCESS","response":"重试成功"}}}}'
""")
            with self.subTest(source=source), self.assertRaises(RuntimeError) as err:
                inv.run("agy", "first", self.root)
            self.assertIsInstance(err.exception, errors.HeadlessPermissionDenied)
            self.assertNotIn("allow-rule", str(err.exception))
            self.assertFalse(inv.cancelled)
            self.assertEqual(inv.run("agy", "retry", self.root), "重试成功")

    def test_no_permission_retry_for_other_errors_or_completed_text(self):
        for message in ("permission denied", "timeout", DENIAL.replace('"command"', '"write"')):
            inv = self.agy(f"echo '{message}' >&2\nexit 1")
            with self.assertRaises(RuntimeError) as err:
                inv.run("agy", "test", self.root)
            self.assertNotIsInstance(err.exception, errors.HeadlessPermissionDenied)
            self.assertNotIn("allow-rule", str(err.exception))
        inv = self.agy(f"echo '{DENIAL}' >&2\n" +
                       """echo '{"event":"result","result":{"status":"SUCCESS","response":"已有答复"}}'""")
        self.assertEqual(inv.run("agy", "test", self.root), "已有答复")
