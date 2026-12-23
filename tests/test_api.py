"""Exercise v1 and the legacy surface against an isolated loopback service."""

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local
import peer
import rooms
import server
from adapters import ADAPTERS, Adapter, Capabilities
from agents import Invocation
from errors import HeadlessPermissionDenied
from registry import Agent


class LocalAPI(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(rooms, "DATA", root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: root))
        stack.enter_context(patch.dict(os.environ, HOME=str(root), PATH=str(root)))
        stack.enter_context(patch.object(ADAPTERS["dsh"], "desktop", root / "none"))
        for preset in ADAPTERS.values():
            (root / preset.binary).symlink_to("/bin/cat")
        self.hub = rooms.Rooms()
        self.hub.schedule = lambda room: None
        self.hub.registry.register("review", "评审", ["/bin/echo", "已答"])
        stack.callback(self.hub.db.close)
        stack.callback(self.hub.shutdown)
        httpd = stack.enter_context(server.DiscussionServer(("127.0.0.1", 0), server.Handler))
        httpd.rooms = self.hub
        self.port = httpd.server_port
        for module in (server, local):
            stack.enter_context(patch.object(module, "PORT", self.port))
        threading.Thread(target=httpd.serve_forever, args=(.01,), daemon=True).start()
        stack.callback(httpd.shutdown)

    def call(self, path, data=None, status=200, **headers):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            raw = json.dumps(data) if data is not None else None
            client.request("POST" if raw else "GET", path, raw, {"Content-Type": "application/json", **headers})
            result = client.getresponse()
            body = json.loads(result.read())
            self.assertEqual(result.status, status, body)
            return body
        finally:
            client.close()

    def test_page_serves_all_composer_dependencies_before_the_app(self):
        def fetch(path, mime):
            client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                client.request("GET", path)
                response = client.getresponse()
                self.assertEqual(response.status, 200, path)
                self.assertEqual(response.headers.get_content_type(), mime, path)
                return response.read().decode("utf-8")
            finally:
                client.close()

        scripts = re.findall(r'<script\b[^>]*\bsrc="([^"]+)"', fetch("/", "text/html"))
        self.assertIn("/drafts.js", scripts)
        self.assertLess(scripts.index("/drafts.js"), scripts.index("/app.js"))
        for src in scripts:
            self.assertTrue(fetch(src, "text/javascript").strip(), src)

    def test_replay_compares_intent_even_when_the_resolved_recipients_are_identical(self):
        initial = {"message": "相同内容", "request_id": "first", "target": "review"}
        first = self.call("/api/v1/turns", initial, 202)
        path = "/api/v1/rooms/" + first["room_id"] + "/turns"
        follow = {**initial, "request_id": "follow"}
        receipt = self.call(path, follow, 202)
        for endpoint, payload in [
                (path, initial),
                ("/api/v1/turns", follow),
                (path, {"message": "相同内容", "request_id": "follow"}),
                (path, {"message": "相同内容", "request_id": "follow", "participants": ["review"]})]:
            with self.subTest(endpoint=endpoint, payload=payload):
                rejected = self.call(endpoint, payload, 409)
                self.assertEqual(rejected["error"]["code"], "request_conflict")
        self.hub.registry.remove("review")
        self.assertEqual(self.call(path, {**follow, "room_id": first["room_id"], "note": False}, 202), receipt)
        self.assertEqual(len(self.hub.room(first["room_id"])["turns"]), 2)

    def test_background_is_distinct_from_request_and_survives_replay_and_readers(self):
        background = "  @Cursor 这个问题上轮由 agy 主持。\n依次发言，互相追问，最后总结。\n"
        args = {"request_id": "scope", "message": "请 @DSH 看看", "participants": ["agy", "cursor", "dsh"],
                "background": background}
        start = self.call("/api/v1/turns", args, 202)
        self.assertEqual(start["actors"], ["dsh"])
        room = "/api/v1/rooms/" + start["room_id"]
        self.assertEqual(self.call("/api/v1/turns", args, 202), start)
        for change in ("", background.strip(), "新材料"):
            conflict = self.call("/api/v1/turns", {**args, "background": change}, 409)
            self.assertEqual(conflict["error"]["code"], "request_conflict")
        self.assertEqual(self.call(room)["title"], args["message"])
        prompts = []
        def reply(inv, actor, prompt, cwd):
            prompts.append(json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1]))
            if len(prompts) == 1:
                raise RuntimeError("请重试")
            return "已读"
        with patch.object(Invocation, "run", reply):
            self.hub.work(start["room_id"])
            self.assertEqual(self.hub.turn(start["id"])["status"], "failed")
            self.hub.change_turn(start["id"], "retry")
            self.hub.work(start["room_id"])
        self.assertEqual(prompts, [[{"发言人": "用户", "内容": args["message"], "背景": background}]] * 2)
        self.assertEqual(self.hub.turn(start["id"])["status"], "done")
        events = self.hub.events(start["room_id"], limit=30)
        try:
            _, event = next(events)
        finally:
            events.close()
        for page in (self.call(room)["turns"][0], self.call(room + "/messages"),
                     self.call("/api/v1/turns/" + str(start["id"])), event["room"]["turns"][0],
                     peer.use_tool("codex", "read_room", {"room_id": start["room_id"]})):
            opening, answer = page["messages"]
            self.assertEqual((opening["body"], opening["background"]), (args["message"], background))
            self.assertNotIn("background", answer)

    def test_background_validation_and_blank_background_keep_legacy_requests_compatible(self):
        payload = {"request_id": "initial", "message": "a", "target": "review"}
        for value in ([], None, 7, False, "x" * 32000):
            self.call("/api/v1/turns", {**payload, "background": value}, 400)
        self.call("/api/v1/turns", {"message": "a", "note": True, "background": "b", "request_id": "n"}, 400)
        self.call("/api/turns", {**payload, "background": "b"}, 400)
        valid = self.call("/api/v1/turns", {**payload, "background": "b" * 31999}, 202)
        self.assertEqual(len(valid["messages"][0]["background"]), 31999)
        normal = {**payload, "request_id": "normal"}
        first = self.call("/api/v1/turns", normal, 202)
        self.assertNotIn("background", first["messages"][0])
        self.assertEqual(first, self.call("/api/v1/turns", {**normal, "background": " \t\r\n"}, 202))
        self.hub.db.execute("UPDATE turns SET request_hash=NULL WHERE id=?", (first["id"],))
        self.call("/api/v1/turns", {**normal, "background": "new"}, 409)

    def test_mcp_invites_and_reads_handoffs_and_http_metadata(self):
        self.hub.registry.register("editor", "编辑", ["/bin/cat", "in/首评.md"])
        tools = {item["name"]: item for item in peer.tool_list("codex")}
        self.assertTrue(tools["read_room_file"]["annotations"]["readOnlyHint"])
        self.assertIn("steps", tools["ask_peer"]["inputSchema"]["properties"])
        with patch.dict(os.environ, TONGXI_RESPONDER="1"):
            self.assertEqual(peer.tool_list("codex"), [])
        args = {"message": "处理附件", "files": [{"path": "input.txt", "content": "原内容"}],
                "steps": [{"agent": "review", "task": "审阅", "output": "首评.md"},
                          {"agent": "editor", "task": "复核", "output": "复核.md"}]}
        first = peer.use_tool("codex", "ask_peer", args, first_wait=False)
        self.hub.work(first["room_id"])
        room = {"room_id": first["room_id"]}
        result = peer.use_tool("codex", "wait_for_reply", {"turn_id": first["turn_id"]})
        self.assertEqual((result["reply"], result["handoff"]["completed"]), ("已答", 2))
        last = peer.use_tool("codex", "list_room_files", {**room, "limit": 2})
        self.assertEqual(last["files"], result["files"][::-1][:2])
        prior = peer.use_tool("codex", "list_room_files", {**room, "before": last["next_before"]})
        self.assertEqual(prior["files"], result["files"][:1])
        read = peer.use_tool("codex", "read_room_file", {**room, "file_id": prior["files"][0]["id"]})
        self.assertEqual(read["content"], "原内容")
        messages = peer.use_tool("codex", "read_room", room)["messages"]
        self.assertEqual(messages[-1]["files"], result["files"][-1:])
        self.assertNotIn("原内容", json.dumps(next(self.hub.events(first["room_id"], limit=30)), ensure_ascii=False))
        self.assertEqual(self.call("/api/v1/rooms/" + first["room_id"] + "/files")["files"], result["files"][::-1])

    def test_text_retry_bounds_follow_a_report_through_mcp_sse_and_http(self):
        args = {"message": "附件评审", "target": "agy", "output": "report.md",
                "files": [{"path": "src/规则.md", "content": "甲" * 48000 + "末"}]}
        first = peer.use_tool("codex", "ask_peer", args, first_wait=False)
        room_id = first["room_id"]
        events = self.hub.events(room_id, limit=30)
        next(events)

        def attempt(inv, actor, prompt, cwd, *, text_only=False):
            if not text_only:
                raise HeadlessPermissionDenied("读取受限", permission="read_file")
            self.assertNotIn("直接返回完整报告正文", prompt)
            return "仅核对开头。\n[[PP:FILE]]\n仅核对开头。\n[[PP:END_FILE]]"

        with patch.object(Invocation, "run", attempt):
            self.hub.work(room_id)
        receipt = peer.use_tool("codex", "wait_for_reply", {"turn_id": first["turn_id"]})
        notice = {"mode": "text", "denied": "read_file",
                  "partial": [{"path": "src/规则.md", "chars": 48000, "total_chars": 48001}]}
        self.assertEqual(receipt["input_notice"], notice)
        self.assertEqual(receipt["files"][-1]["path"], "report.md")
        report = receipt["files"][-1]
        self.assertTrue(report["based_on_excerpts"])
        self.assertNotIn("based_on_excerpts", receipt["files"][0])
        self.assertEqual(peer.use_tool("codex", "list_room_files", {"room_id": room_id})["files"][0], report)
        doc = peer.use_tool("codex", "read_room_file", {"room_id": room_id, "file_id": report["id"]})
        self.assertEqual(doc, {**report, "content": "仅核对开头。\n"})
        self.assertNotIn("src/规则.md", json.dumps(doc, ensure_ascii=False))
        self.assertNotIn("甲", json.dumps(receipt, ensure_ascii=False))
        page = peer.use_tool("codex", "read_room", {"room_id": room_id})
        self.assertEqual(page["latest_turn"]["input_notice"], notice)
        self.assertEqual(page["messages"][-1]["input_notice"], notice)
        kind, update = next(events)
        self.assertEqual(kind, "turns")
        for data in (update["room"], self.call("/api/v1/rooms/" + room_id)):
            self.assertEqual(data["turns"][0]["messages"][-1]["input_notice"], notice)
            self.assertEqual(data["turns"][0]["messages"][-1]["files"], [report])
        later = self.hub.submit({"room_id": room_id, "target": "review", "message": "核对报告",
                                 "files": [{"id": report["id"]}], "request_id": "later"})
        with patch.object(Invocation, "run", return_value="已检查") as review:
            self.hub.work(room_id)
        self.assertIn("基于节选生成", review.call_args.args[1])
        self.assertEqual(self.hub.turn(later["id"])["messages"][0]["files"], [report])

    def test_limited_pass_survives_a_later_retry_in_http_sse_and_mcp(self):
        args = {"message": "请大家依次评审，不用总结", "participants": ["agy", "cc"],
                "files": [{"path": "input.txt", "content": "x" * 50001}]}
        first = peer.use_tool("codex", "ask_peer", args, first_wait=False)
        room = first["room_id"]
        turn = {"turn_id": first["turn_id"]}
        events = self.hub.events(room, limit=30)
        next(events)
        calls = []

        def attempt(inv, actor, prompt, cwd, *, text_only=False):
            calls.append((actor, text_only))
            if actor == "agy":
                if not text_only:
                    raise HeadlessPermissionDenied("命令受限", permission="command")
                return "不能判断\n[[PP:PASS]]"
            if calls.count(("cc", False)) == 1:
                raise RuntimeError("临时失败")
            return "已核对"

        expected = [{"from": "agy", "step": 1, "input_file_ids": [first["files"][0]["id"]],
                     "mode": "text", "denied": "command",
                     "partial": [{"path": "input.txt", "chars": 48000, "total_chars": 50001}]}]
        with patch.object(Invocation, "run", attempt):
            self.hub.work(room)
            failed = peer.use_tool("codex", "wait_for_reply", turn)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["input_notices"], expected)
            self.assertEqual(peer.use_tool("codex", "retry_turn", turn)["input_notices"], expected)
            self.hub.work(room)
        self.assertEqual(calls, [("agy", False), ("agy", True), ("cc", False), ("cc", False)])
        kind, update = next(events)
        self.assertEqual(kind, "turns")
        for data in (update["room"]["turns"][0], self.call("/api/v1/rooms/" + room)["turns"][0],
                     peer.use_tool("codex", "wait_for_reply", turn),
                     peer.use_tool("codex", "read_room", {"room_id": room})["latest_turn"]):
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["input_notices"], expected)
            self.assertNotIn("不能判断", json.dumps(data, ensure_ascii=False))
            self.assertNotIn("[[PP:", json.dumps(data))

    def test_full_text_can_update_target_even_when_another_file_is_truncated(self):
        def attempt(inv, actor, prompt, cwd, *, text_only=False):
            if not text_only:
                raise HeadlessPermissionDenied("命令受限", permission="command")
            self.assertIn("同名", prompt)
            return "更新说明\n[[PP:FILE]]\n完整新稿\n[[PP:END_FILE]]"

        for i, extra in enumerate(([], [{"path": "b", "content": "y" * 50000}])):
            text = "甲" * (48000 if not extra else 5)
            turn = self.hub.submit({"request_id": f"edit-{i}", "target": "agy", "message": "修改说明",
                                    "files": [{"path": "a.md", "content": text}, *extra], "output": "a.md"})
            with patch.object(Invocation, "run", attempt):
                self.hub.work(turn["room_id"])
            receipt = peer.use_tool("codex", "wait_for_reply", {"turn_id": turn["id"]})
            self.assertEqual(receipt["status"], "done", receipt)
            self.assertEqual(receipt["files"][-1]["parent_id"], receipt["files"][0]["id"])
            self.assertEqual(self.hub.read_room_file(turn["room_id"], receipt["files"][-1]["id"])["content"],
                             "完整新稿\n")
            partial = [{"path": "b", "chars": 47995, "total_chars": 50000}] if extra else []
            self.assertEqual(receipt["input_notice"], {"mode": "text", "denied": "command", "partial": partial})

    def test_web_edit_is_a_revision_and_keeps_other_files_and_the_running_turn(self):
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        initial = self.call("/api/v1/turns", {
            "message": "评审", "request_id": "start", "target": "review",
            "files": [{"path": "app.py", "content": "v1"}, {"path": "README.md", "content": "notes"}]
        }, 202, **headers)
        room = initial["room_id"]
        base = "/api/v1/rooms/" + room
        code, notes = initial["messages"][0]["files"]
        edit = {"request_id": "edit", "message": "保存了新版本。", "note": True,
                "add_files": [{"path": "app.py", "content": "v2", "parent_id": code["id"]}]}
        saved = self.call(base + "/turns", edit, **headers)
        self.assertEqual(saved, self.call(base + "/turns", edit, **headers))
        revised = saved["messages"][0]["files"][0]
        self.assertEqual((revised["parent_id"], revised["version"], revised["actor"]), (code["id"], 2, "you"))
        self.assertEqual(self.hub.turn(initial["id"])["status"], "queued")
        self.assertEqual(self.call(base + "/files/" + str(code["id"]))["content"], "v1")
        self.assertEqual(self.call(base + "/files/" + str(revised["id"]))["content"], "v2")
        self.hub.work(room)
        first_inputs = self.hub.turn(initial["id"])["messages"][-1]["input_file_ids"]
        self.assertCountEqual(first_inputs, [code["id"], notes["id"]])
        self.call(base + "/turns", {"request_id": "again", "target": "review", "message": "再次复核"}, 202, **headers)
        self.hub.work(room)
        expected = [notes["id"], revised["id"]]
        self.assertCountEqual(self.call(base)["turns"][-1]["messages"][-1]["input_file_ids"], expected)
        self.assertCountEqual(self.call(base + "/messages")["messages"][-1]["input_file_ids"], expected)
        snapshot = next(self.hub.events(room, limit=30))[1]
        self.assertCountEqual(snapshot["room"]["turns"][-1]["messages"][-1]["input_file_ids"], expected)
        self.call(base + "/turns", {**edit, "add_files": [{"id": notes["id"]}]}, 409, **headers)

    def test_edits_validate_room_path_and_combined_selection_atomically(self):
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        args = {"message": "分享", "note": True, "add_files": [{"path": "src", "content": "old"}]}
        first, second = [self.call("/api/v1/turns", dict(args, request_id=k), **headers) for k in ("a", "b")]
        base = "/api/v1/rooms/" + first["room_id"]
        original = first["messages"][0]["files"][0]
        other = second["messages"][0]["files"][0]
        for patch_data, status in [
            ({"files": []}, 400),
            ({"add_files": [{"path": "other", "content": "x", "parent_id": original["id"]}]}, 400),
            ({"add_files": [{"path": "src", "content": "x", "parent_id": other["id"]}]}, 404),
            ({"add_files": [{"path": "src", "content": "x", "parent_id": True}]}, 400),
            ({"add_files": [{"path": "src/file", "content": "x"}]}, 400),
            ({"workspace": str(rooms.DATA), "add_files": [{"path": "rooms.sqlite3"}]}, 400),
        ]:
            self.call(base + "/turns", {**args, "request_id": "edit", **patch_data}, status, **headers)
        self.assertEqual(self.call(base + "/files")["files"], [original])
        self.assertEqual(len(self.call(base)["turns"]), 1)

    def test_web_body_budget_is_reserved_for_utf8_files_only(self):
        text = "文档正文\r\n" * 35000
        payload = {"request_id": "t", "message": "分享", "note": True}
        path = "/api/v1/turns"
        self.call(path, {**payload, "files": [{"path": "too_big", "content": "x" * 1048577}]}, 413)
        self.call(path, {**payload, "message": "x" * 300000, "files": [{"path": "small", "content": "a"}]}, 413)
        result = self.call(path, {**payload, "files": [{"path": "large.txt", "content": text}]},
                           Origin=f"http://127.0.0.1:{self.port}")
        file = result["messages"][0]["files"][0]
        self.assertEqual(file["size"], len(text.encode()))
        self.assertNotIn("content", file)
        self.assertEqual(self.hub.read_room_file(result["room_id"], file["id"])["content"], text)

    def test_cli_file_delivery_and_reads(self):
        self.hub.schedule = self.hub.scheduler.schedule
        (rooms.DATA / "input.txt").write_text("本地原文")
        self.hub.registry.register("copy", "复制", ["/bin/cat", "in/input.txt"])
        def cli(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-B", str(Path(peer.__file__)), "codex", *args], timeout=8, text=True,
                stderr=subprocess.PIPE, env={**os.environ, "TONGXI_PORT": str(self.port)}))
        result = cli("ask", "评审", "--workspace", str(rooms.DATA), "--file", "input.txt",
                     "--step", "copy", "report.md", "复制", "--step", "review", "check.md", "核对")
        self.assertEqual(result["status"], "done")
        room = result["room_id"]
        listed = cli("files", "--room", room)["files"]
        self.assertEqual(len(listed), 3)
        self.assertEqual(cli("file", "--room", room, "--file-id", str(listed[1]["id"]))["content"], "本地原文")

    def test_handoff_contract_rejects_invalid_and_ambiguous_submissions(self):
        path = "/api/v1/turns"
        step = {"agent": "review", "task": "写", "output": "a.md"}
        base = {"message": "问题", "request_id": "r"}
        for data in ({"steps": []}, {"steps": [step], "target": "review"}, {"steps": [{"agent": "review"}]},
                     {"output": "/absolute"}, {"steps": [step], "output": "a.md"},
                     {"output": "x", "note": True}, {"steps": [step], "note": True},
                     {"files": [{"path": "a", "content": None}]}, {"files": ["a"]}):
            self.call(path, {**base, **data}, 400)
        (rooms.DATA / "source").write_text("原始文件")
        result = self.call(path, {**base, "files": ["source"], "workspace": str(rooms.DATA)}, 400,
                           Origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(result["error"]["code"], "workspace_required")
        self.assertFalse(self.hub.list_rooms())

    def test_replay_distinguishes_workspace_and_operation(self):
        note = {"message": "项目", "note": True, "request_id": "same"}
        data = {**note, "workspace": str(rooms.DATA)}
        original = self.call("/api/v1/turns", data)
        self.assertEqual(self.call("/api/v1/turns", {**data, "workspace": str(rooms.DATA) + "/."}), original)
        self.call("/api/v1/turns", note, 409)
        self.call("/api/v1/rooms", {"title": "项目", "request_id": "same"}, 409)
        self.call("/api/v1/rooms", {"title": "项目", "request_id": "room"}, 201)
        self.call("/api/v1/turns", {**note, "request_id": "room"}, 409)

    def test_legacy_receipts_preserve_room_scope_and_note_intent(self):
        note = {"message": "存档", "note": True, "request_id": "note"}
        initial = self.call("/api/v1/turns", note)
        room = self.call("/api/v1/rooms", {"title": "单独建房", "request_id": "room"}, 201)
        url = f"/api/v1/rooms/{room['id']}/turns"
        invite = {"message": "讨论", "target": "review", "request_id": "ask"}
        turn = self.call(url, invite, 202)
        with self.hub.db:
            self.hub.db.execute("UPDATE turns SET request_hash=NULL")
        self.assertEqual(self.call("/api/v1/turns", note), initial)
        self.assertEqual(self.call(url, invite, 202), turn)
        self.call(f"/api/v1/rooms/{initial['room_id']}/turns", note, 409)
        self.call("/api/v1/turns", invite, 409)
        self.call("/api/v1/turns", {**note, "note": False}, 409)

    def test_legacy_daemon_supports_mcp_reads_submissions_and_turn_controls(self):
        original = server.dispatch

        def legacy(service, method, path, *args):
            if path == "/api/health":
                return 200, {"service": local.SERVICE}
            if path.startswith("/api/v1/"):
                raise rooms.Problem("旧服务没有此接口。", 404)
            return original(service, method, path, *args)

        with patch.object(server, "dispatch", legacy):
            self.assertEqual(local.server_api(), local.LEGACY_API)
            with self.assertRaisesRegex(local.LocalError, "不支持文件交接"):
                peer.use_tool("codex", "ask_peer", {"message": "末次", "output": "x.md"}, first_wait=False)
            self.assertFalse(self.hub.list_rooms())
            self.assertTrue(peer.use_tool("codex", "list_agents", {})["agents"])
            first = peer.use_tool("codex", "ask_peer", {"message": "开题", "target": "review"}, first_wait=False)
            args = {"turn_id": first["turn_id"]}
            self.assertEqual(peer.use_tool("codex", "stop_turn", args)["status"], "stopped")
            self.assertEqual(peer.use_tool("codex", "retry_turn", args)["phase"], "queued")
            self.hub.work(first["room_id"])
            self.assertEqual(peer.use_tool("codex", "wait_for_reply", args)["reply"], "已答")
            room = {"room_id": first["room_id"]}
            peer.use_tool("codex", "post_message", {**room, "message": "补充"})
            read = peer.use_tool("codex", "read_room", {**room, "limit": 1})
            self.assertEqual([m["body"] for m in read["messages"]], ["补充"])
            prev = peer.use_tool("codex", "read_room", {**room, "before": read["next_before"]})
            self.assertEqual([m["body"] for m in prev["messages"]], ["开题", "已答"])
            self.assertEqual(len(peer.use_tool("codex", "list_rooms", {})["rooms"]), 1)

    def test_newcomer_stays_with_room_members_without_a_global_fallback(self):
        initial = self.hub.submit({"actor": "codex", "target": "review", "message": "开题", "request_id": "a"})
        path = "/api/v1/rooms/" + initial["room_id"] + "/turns"
        follow = {"actor": "cc", "message": "继续", "request_id": "b"}
        invited = self.call(path, follow, 202)
        self.assertEqual(invited["participants"], ["codex", "review"])
        self.hub.registry.remove("review")
        self.hub.registry.remove("codex")
        rejected = self.call(path, {**follow, "request_id": "c"}, 400)
        self.assertEqual(rejected["error"]["code"], "participants_unavailable")
        self.assertEqual(len(self.hub.room(initial["room_id"])["turns"]), 2)

    def test_saved_permission_errors_are_readable_without_overwriting_history(self):
        def denied(tool):
            return (f'agy 未能答复。jetski: no output produced — a tool required the "{tool}" permission '
                    'that headless mode cannot prompt for, so it was auto-denied. '
                    f'Add an allow-rule under permissions.allow in settings.json (e.g. {tool}(<target>)). '
                    'Alternatively, re-run with --dangerously-skip-permissions to auto-approve all tools.')

        for tool, action in (("command", "执行命令"), ("read_file", "读取文件")):
            with self.subTest(tool=tool):
                raw = denied(tool) + " Codex 本次发言超时。"
                expected = f"agy 未能答复。{action}需要授权，后台无法弹窗确认。 Codex 本次发言超时。"
                # Text quoted by a user is ordinary content, even when it matches a diagnostic.
                turn = self.hub.submit({"message": raw, "target": "agy", "request_id": tool})
                room, tid = turn["room_id"], turn["id"]
                self.hub.repo.set_status(tid, "failed", raw)
                for view in (self.call(f"/api/v1/turns/{tid}"),
                             self.call(f"/api/v1/rooms/{room}")["turns"][0],
                             next(self.hub.events(room, limit=30))[1]["room"]["turns"][0]):
                    self.assertEqual(view["error"], expected)
                    self.assertEqual(view["status"], "failed")
                    self.assertEqual(view["messages"][0]["body"], raw)
                receipt = peer.use_tool("codex", "wait_for_reply", {"turn_id": tid})
                self.assertEqual(receipt["detail"], expected)
                self.assertEqual(self.hub.repo.turn_row(tid)["error"], raw)
                self.assertEqual(self.call(f"/api/v1/turns/{tid}/retry", {})["error"], "")

    def test_snapshot_includes_the_live_turn_outside_the_history_window(self):
        initial = self.hub.submit({"message": "第一问", "target": "review", "request_id": "a"})
        room = initial["room_id"]
        for i in range(35):
            self.hub.submit({"message": str(i), "request_id": str(i), "room_id": room, "note": True})
        snapshots = []

        def run(inv, actor, *args):
            inv.progress("回复中", "")
            snapshots.append(next(self.hub.events(room, limit=30))[1])
            return "完成"

        with patch.object(Invocation, "run", run):
            self.hub.work(room)
        data, = snapshots
        self.assertEqual(len(data["room"]["turns"]), 30)
        self.assertEqual(data["active_turn"]["id"], initial["id"])
        self.assertEqual(data["drafts"][0]["body"], "回复中")
        self.assertNotIn("active_turn", next(self.hub.events(room, limit=30))[1])

    def test_creation_replay_workspace_binding_and_scoped_turns(self):
        args = {"title": "独立建房", "request_id": "create"}
        room = self.call("/api/v1/rooms", args, 201)
        path = "/api/v1/rooms/" + room["id"]
        self.assertEqual(self.call(path)["turns"], [])
        self.assertEqual(self.call(path + "/messages")["messages"], [])
        self.assertEqual(self.call("/api/v1/rooms", args, 201), room)
        self.assertEqual(len(self.call("/api/rooms")["rooms"]), 1)
        rejected = self.call("/api/v1/rooms", {**args, "title": "其他"}, 409)
        self.assertEqual((rejected["error"]["code"], rejected["request_id"]), ("request_conflict", "create"))
        invite = {"message": "评审一下", "participants": ["review"], "request_id": "ask",
                  "workspace": str(rooms.DATA)}
        turn = self.call(path + "/turns", invite, 202)
        self.assertEqual(self.call(path + "/turns", invite, 202), turn)
        self.assertEqual(turn["request_id"], "ask")
        self.assertEqual(self.call("/api/v1/rooms", args, 201)["workspace"], str(rooms.DATA))
        action = "/api/v1/turns/" + str(turn["id"])
        self.assertEqual(self.call(action + "/stop", {})["status"], "stopped")
        self.assertEqual(self.call(action + "/retry", {})["status"], "queued")
        self.hub.work(room["id"])
        self.assertEqual(self.call(action + "?wait=1")["messages"][-1]["body"], "已答")
        self.assertEqual(self.call(path + "/turns", invite)["status"], "done")
        self.assertEqual(len(self.call(path)["turns"]), 1)

    def test_legacy_contract_and_atomic_open_share_the_same_data(self):
        data = {"message": "第一句", "note": True, "request_id": "new"}
        turn = self.call("/api/v1/turns", data)
        legacy = self.call("/api/turns", data)
        self.assertEqual(turn, {**legacy, "request_id": "new"})
        room = turn["room_id"]
        self.assertEqual(self.call("/api/rooms/" + room)["turns"], [legacy])
        self.assertNotIn("next_before", self.call("/api/snapshot?room=" + room)["room"])
        self.assertEqual(self.call("/api/health"), {"service": local.SERVICE})
        self.assertEqual(local.server_api(), local.API)
        self.assertEqual(self.call("/api/v1/health")["api_version"], "v1")
        self.assertIsInstance(self.call("/api/turns/999", status=404)["error"], str)

    def test_v1_errors_and_web_identity(self):
        args = {"message": "新讨论", "actor": "codex", "request_id": "id", "target": "review"}
        path = "/api/v1/turns"
        web = {"Origin": f"http://127.0.0.1:{self.port}"}
        self.assertEqual(self.call(path, args, 403, **web)["error"]["code"], "forbidden")
        for data, code in [({**args, "target": "unknown"}, "unknown_agent"),
                           ({**args, "images": ["unsupported"]}, "unknown_field"),
                           ({**args, "request_id": " "}, "invalid_request_id")]:
            body = self.call(path, data, 400)
            self.assertEqual(body["error"]["code"], code)
            self.assertTrue(body["request_id"])
        self.assertFalse(self.hub.list_rooms())
        turn = self.call(path, args, 202)
        room = "/api/v1/rooms/" + turn["room_id"]
        mismatch = self.call(room + "/turns", {**args, "room_id": "different"}, 400)
        self.assertEqual(mismatch["error"]["code"], "room_mismatch")
        for query in ("?limit=0", "?limit=101", "?limit=x", "?limit=", "?before=-2", "?before=9223372036854775808"):
            self.assertEqual(self.call(room + "/messages" + query, status=400)["error"]["code"], "invalid_parameter")
        self.assertEqual(self.call(room + "/turns", status=405)["error"]["code"], "method_not_allowed")
        with self.assertRaises(local.ServiceError) as failure:
            local.request("GET", "/api/v1/turns/999")
        self.assertEqual((failure.exception.code, failure.exception.status), ("turn_not_found", 404))
        self.assertTrue(failure.exception.request_id)

    def test_message_cursor_follows_display_order_even_when_an_old_turn_is_retried(self):
        first = self.hub.submit({"message": "第一问", "target": "review", "request_id": "q"})
        room = first["room_id"]
        path = "/api/v1/rooms/" + room
        self.hub.change_turn(first["id"], "stop")
        for i in range(68):
            self.hub.submit({"room_id": room, "note": True, "message": str(i), "request_id": str(i)})
        self.hub.change_turn(first["id"], "retry")
        self.hub.work(room)
        expected = ["第一问", "已答", *map(str, range(68))]
        for route in (path, path + "/messages"):
            results, cursor = [], None
            while True:
                page = self.call(route + "?limit=23" + (f"&before={cursor}" if cursor else ""))
                rows = page["messages"] if "messages" in page else [m for t in page["turns"] for m in t["messages"]]
                results[:0] = [m["body"] for m in rows]
                cursor = page["next_before"]
                if cursor is None:
                    break
            self.assertEqual(results, expected)
        other = self.hub.submit({"message": "其他", "request_id": "other", "note": True})
        invalid = self.call(path + "?before=" + str(other["id"]), status=400)
        self.assertEqual(invalid["error"]["code"], "invalid_cursor")
        invalid = self.call(path + "/messages?before=" + str(other["messages"][0]["id"]), status=400)
        self.assertEqual(invalid["error"]["code"], "invalid_cursor")
        with patch.object(self.hub, "room", side_effect=AssertionError("MCP read full room")):
            last = peer.use_tool("review", "read_room", {"room_id": room})
            self.assertEqual(last["total_messages"], 70)
            self.assertEqual(last["latest_turn"]["reply"], "67")
            self.assertEqual([m["body"] for m in last["messages"]], expected[-30:])
            older = peer.use_tool("review", "read_room", {"room_id": room, "before": last["next_before"], "limit": 2})
            self.assertEqual([m["body"] for m in older["messages"]], expected[-32:-30])

    def test_event_window_coalesces_changes_and_resets_when_subscriber_falls_behind(self):
        initial = self.hub.submit({"message": "开始", "note": True, "request_id": "start"})
        room = initial["room_id"]

        def note(index):
            return self.hub.submit({"room_id": room, "message": str(index), "note": True, "request_id": str(index)})

        for i in range(40):
            note(i)
        events = self.hub.events(room, heartbeat=.05, limit=30)
        name, data = next(events)
        self.assertEqual((name, len(data["room"]["turns"])), ("snapshot", 30))
        self.assertIsNotNone(data["room"]["next_before"])
        updates = [note(40), note(41)]
        kind, change = next(events)
        self.assertEqual((kind, change["room"]["turns"]), ("turns", updates))
        self.assertNotIn("next_before", change["room"])
        self.hub.registry.remove("review")
        self.hub.list_agents()
        kind, change = next(events)
        self.assertEqual((kind, change["room"]["turns"]), ("turns", []))
        for i in range(42, 180):
            note(i)
        kind, change = next(events)
        self.assertEqual((kind, len(change["room"]["turns"])), ("snapshot", 30))
        self.assertEqual(change["room"]["turns"][-1]["messages"][0]["body"], "179")

    def test_capabilities_follow_executable_and_are_shared_by_api_and_mcp(self):
        catalog = self.call("/api/v1/agents")
        self.assertEqual(catalog, peer.use_tool("codex", "list_agents", {}))
        agents = {a["id"]: a["capabilities"] for a in catalog["agents"]}
        for key in ADAPTERS:
            self.assertEqual(agents[key], {"streaming": True, "model_reporting": True,
                                           "images": False, "context_reuse": False,
                                           "file_input": True, "file_output": False})
        self.assertFalse(agents["review"]["model_reporting"])
        self.hub.registry.register("codex", "替换", ["/bin/echo", "纯文本"])
        replaced = next(a for a in self.call("/api/v1/agents")["agents"] if a["id"] == "codex")
        self.assertEqual(replaced["capabilities"], agents["review"])
        self.assertNotIn("capabilities", self.call("/api/agents")["agents"][0])
        self.assertNotIn("command", replaced)

    def test_final_only_adapter_skips_drafts(self):
        class FinalOnly(Adapter):
            capabilities = Capabilities(streaming=False)

        invocation = Invocation({"final": Agent("final", "最终答复", ("/bin/echo", "完成"), FinalOnly())})
        received = []
        invocation.progress = lambda *items: received.append(items)
        self.assertEqual(invocation.run("final", "问题", rooms.DATA), "完成")
        self.assertEqual(received, [])


if __name__ == "__main__":
    unittest.main()
