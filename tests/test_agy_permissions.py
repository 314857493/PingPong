"""Session-only attachment access and actual agy stream boundaries."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adapters.agy import AgyReply, adapter
from errors import HeadlessPermissionDenied


DENIAL = ('a tool required the "read_file" permission that headless mode cannot prompt for, '
          'so it was auto-denied.')


class SessionRules(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        home = patch.dict(os.environ, HOME=tmp.name)
        home.start()
        self.addCleanup(home.stop)
        self.profile = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        self.profile.parent.mkdir(parents=True)

    def prepare(self, prepare=adapter.prepare_files):
        args, reply = prepare(["agy"], "评审", self.root, lambda *_: None)
        self.assertNotIn("personal", " ".join(args))
        self.assertIn("--sandbox", args)
        self.assertNotIn("--dangerously-skip-permissions", args)
        settings = json.loads(args[args.index("--settings") + 1]) if "--settings" in args else {}
        return settings, reply

    def test_personal_grants_do_not_expand_or_disable_attachment_access(self):
        for rules in ({"allow": ["read_url(personal.example)"]},
                      {"allow": ["read_file(/personal)", "command(*)", "write_file(*)"],
                       "ask": ["write_file(/personal)"], "deny": ["command(personal)"]}):
            profile = json.dumps({"permissions": rules, "model": "personal"})
            self.profile.write_text(profile)
            settings, reply = self.prepare()
            self.assertEqual(settings["permissions"], {
                "deny": ["command(*)", "write_file(*)"],
                "allow": [f"read_file({self.root/'in'})", f"read_file({self.root/'manifest.json'})"]})
            self.assertFalse(settings["allowNonWorkspaceAccess"])
            self.assertNotIn("allow", self.prepare(adapter.prepare_text)[0]["permissions"])
            self.assertEqual(self.profile.read_text(), profile)
            with self.assertRaises(HeadlessPermissionDenied) as caught:
                reply.result(DENIAL)
            self.assertEqual(caught.exception.permission, "read_file")

    def test_personal_restrictions_and_unknown_rules_never_trigger_inline_bypass(self):
        for content in ('{"permissions":{"ask":["read_file(*)"],"allow":["read_url(personal.example)"]}}',
                        '{"permissions":{"deny":["read_file(/personal)"]}}',
                        '{"permissions":{"deny":["read_url(personal.example)"]}}',
                        '{"permissions":{"future":["personal"]}}',
                        '{"permissions":{"ask":"read_file(*)"}}',
                        '{"permissions":{"deny":[null]}}', '{"permissions":null}', '[]', '{'):
            self.profile.write_text(content)
            for prepare in (adapter.prepare_files, adapter.prepare_legacy):
                with self.subTest(profile=content, method=prepare.__name__):
                    settings, reply = self.prepare(prepare)
                    self.assertNotIn("permissions", settings)
                    self.assertIn("读取文件", reply.result(DENIAL)[2])
                    self.assertEqual(self.profile.read_text(), content)

    def test_project_discussion_does_not_drop_an_existing_project_read_grant(self):
        self.profile.write_text('{"permissions":{"allow":["read_file(/personal/repo)"]}}')
        settings, _ = self.prepare(adapter.prepare)
        self.assertNotIn("permissions", settings)
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        self.assertEqual(self.prepare(adapter.prepare_files)[0]["permissions"]["allow"],
                         [f"read_file({self.root/'in'})", f"read_file({self.root/'manifest.json'})"])

    def test_special_parent_does_not_widen_scope_or_bypass_a_restriction(self):
        base = self.root / "records[local]"
        with patch("adapters.agy.tempfile.gettempdir", return_value=str(base)):
            self.assertEqual(adapter.handoff_base(base), base)
        with patch("adapters.agy.tempfile.gettempdir", return_value=str(self.root)):
            self.assertEqual(adapter.handoff_base(base), self.root)
            self.profile.write_text('{"permissions":{"ask":["read_file(*)"]}}')
            self.assertEqual(adapter.handoff_base(base), base)


class ToolDiagnostics(unittest.TestCase):
    def setUp(self):
        self.reply = AgyReply("", lambda *_: None)

    def tool(self, **info):
        self.reply.handle({"event": "step_update", "step_update": {
            "step_index": 4, "state": "DONE", "step_type": "tool", "tool_info": info}})

    def finish(self, **result):
        self.reply.handle({"event": "result", "result": result})

    def test_denial_in_success_does_not_hide_the_answer_or_the_warning(self):
        self.tool(name="view_file", error={"type": "PERMISSION_DENIED", "message": "读取受限"})
        self.finish(status="SUCCESS", response="已核对第一份文件")
        self.assertEqual(self.reply.result("")[0], "已核对第一份文件")
        self.assertEqual(self.reply.permission_denied, "read_file")

    def test_stderr_denial_and_success(self):
        self.finish(status="SUCCESS", response="部分答复")
        self.assertEqual(self.reply.result(DENIAL.replace("read_file", "command"))[0], "部分答复")
        self.assertEqual(self.reply.permission_denied, "command")

    def test_explicit_denial_stops_inline_retry_even_with_headless_stderr(self):
        self.tool(name="view_file", error={"type": "PERMISSION_REJECTED"})
        self.finish(status="FAILED", error="no output")
        self.assertIn("读取文件", self.reply.result(DENIAL)[2])

    def test_explicit_result_code_wins_over_auto_denial_text(self):
        self.finish(status="FAILED", error={"type": "TOOL_ERROR", "code": "PERMISSION_DENIED",
                                            "message": DENIAL})
        self.assertIn("读取文件受限", self.reply.result(DENIAL)[2])
        self.assertEqual(self.reply.permission_denied, "read_file")

    def test_earlier_tool_denial_does_not_reclassify_an_unrelated_failure(self):
        self.tool(name="view_file", error={"message": DENIAL})
        self.finish(status="FAILED", error="模型连接中断")
        self.assertEqual(self.reply.result(DENIAL)[2], "模型连接中断")

    def test_auto_denial_identifies_the_tool_without_english_prose(self):
        self.finish(status="FAILED", error={"code": "PERMISSION_AUTO_DENIED", "tool_name": "run_command"})
        with self.assertRaises(HeadlessPermissionDenied) as caught:
            self.reply.result("")
        self.assertEqual(caught.exception.permission, "command")

    def test_stale_diagnostic_in_file_or_response_is_not_a_tool_error(self):
        self.tool(name="view_file", output=DENIAL, parameters={"path": DENIAL})
        self.finish(status="SUCCESS", response=DENIAL)
        self.assertEqual(self.reply.result(""), (DENIAL, "", ""))
        self.assertFalse(self.reply.permission_denied)

    def test_generic_service_403_is_not_a_file_permission(self):
        self.finish(status="FAILED", error={"code": "PERMISSION_DENIED", "message": "HTTP 403"})
        self.assertIn("HTTP 403", self.reply.result("")[2])
        self.assertFalse(self.reply.permission_denied)

    def test_nameless_permission_code_is_still_a_restriction_on_success(self):
        for source in ("tool", "terminal"):
            for code in ("PERMISSION_DENIED", "PERMISSION_REJECTED"):
                with self.subTest(source=source, code=code):
                    reply = AgyReply("", lambda *_: None)
                    error = {"code": code}
                    result = {"status": "SUCCESS", "response": "部分意见"}
                    if source == "tool":
                        reply.handle({"event": "step_update", "step_update": {
                            "step_type": "tool", "tool_info": {"error": error}}})
                    else:
                        result["error"] = error
                    reply.handle({"event": "result", "result": result})
                    self.assertEqual(reply.result("")[0], "部分意见")
                    self.assertEqual(reply.permission_denied, "tool")
                    self.assertFalse(reply.allow_text_retry)

    def test_terminal_code_string_only_marks_a_nonempty_restricted_reply(self):
        self.finish(status="SUCCESS", response="局部意见", error="PERMISSION_DENIED")
        self.assertEqual(self.reply.result("")[0], "局部意见")
        self.assertEqual(self.reply.permission_denied, "tool")
        self.assertFalse(self.reply.allow_text_retry)
