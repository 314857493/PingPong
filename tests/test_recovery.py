"""Regression coverage for durable invitations, workspace binding and MCP observers."""

import http.client
import json
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import local
import peer
import rooms
import server


class Recovery(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.root = Path(self.resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.resources.enter_context(patch.object(rooms, "DATA", self.root))
        self.resources.enter_context(patch.object(rooms, "private_dir", lambda: self.root))

    def hub(self):
        hub = rooms.Rooms()
        for key in ("agy", "codex"):
            hub.registry.register(key, None, ["/bin/cat"])
        self.resources.callback(hub.db.close)
        self.resources.callback(hub.shutdown)
        hub.schedule = lambda room_id: None  # Tests explicitly advance the worker.
        return hub

    def test_lost_receipts_and_idempotent_replay(self):
        hub = self.hub()
        keys = []

        def lost_reply(method, path, payload=None, **kwargs):
            if method == "GET":
                raise http.client.IncompleteRead(b"")
            turn = hub.submit(payload)
            keys.append(payload["request_id"])
            if len(keys) == 1:
                raise http.client.RemoteDisconnected("Lost response after commit")
            return turn

        args = {"message": "评审", "workspace": str(self.root)}
        with patch.object(peer, "ensure_server"), patch.object(peer, "request", side_effect=lost_reply):
            data = peer.use_tool("codex", "ask_peer", args)
            self.assertEqual((data["status"], data["phase"]), ("pending", "reconnecting"))
            self.assertEqual(keys, [data["request_id"]] * 2)
            same = peer.use_tool("codex", "ask_peer", {**args, "request_id": data["request_id"]}, first_wait=False)
            self.assertEqual(data["turn_id"], same["turn_id"])
            self.assertEqual(len(hub.room(data["room_id"])["turns"]), 1)
            with self.assertRaises(rooms.Problem) as conflict:
                peer.use_tool("codex", "ask_peer", {**args, "request_id": data["request_id"],
                                                   "workspace": str(APP)})
            self.assertEqual(conflict.exception.status, 409)

    def test_lost_submit_with_unreachable_service_returns_reusable_key(self):
        hub = self.hub()
        args = {"message": "同一份邀请"}

        def committed(method, path, payload):
            hub.submit(payload)
            raise http.client.IncompleteRead(b"")

        with patch.object(peer, "ensure_server", side_effect=[None, peer.LocalError("暂时离线")]), \
                patch.object(peer, "request", side_effect=committed):
            unknown = peer.use_tool("codex", "ask_peer", args)
        self.assertEqual(unknown["status"], "unconfirmed")
        with patch.object(peer, "ensure_server"), \
                patch.object(peer, "request", side_effect=lambda method, path, payload: hub.submit(payload)):
            receipt = peer.use_tool("codex", "ask_peer", {**args, "request_id": unknown["request_id"]}, first_wait=False)
        self.assertEqual(receipt["turn_id"], 1)
        self.assertEqual(len(hub.list_rooms()), 1)

    def test_blank_optional_keys_and_one_call_fast_replies(self):
        hub = self.hub()

        def immediate(method, path, payload=None, **kwargs):
            if method == "POST":
                return hub.submit(payload)
            turn_id = int(path.split("/")[-1].split("?")[0])
            hub.work(hub.turn(turn_id)["room_id"])
            return hub.turn(turn_id)

        with patch.object(peer, "ensure_server"), patch.object(peer, "request", side_effect=immediate), \
                patch.object(rooms.Invocation, "run", return_value="快答"):
            keys = set()
            for key in (None, "", "   "):
                reply = peer.use_tool("codex", "ask_peer", {"message": "再次独立提问", "request_id": key})
                self.assertEqual((reply["status"], reply["reply"]), ("done", "快答"))
                keys.add(reply["request_id"])
            self.assertEqual(len(keys), 3)
            with self.assertRaises(peer.LocalError):
                peer.use_tool("codex", "ask_peer", {"message": "无效编号", "request_id": 123})
        with self.assertRaises(rooms.Problem):
            hub.submit({"message": "直接接口", "note": True, "request_id": "  "})

    def test_optional_null_mcp_params_preserve_response_id(self):
        port = self.serve(self.hub())
        requests = [{"jsonrpc": "2.0", "id": 17, "method": "ping", "params": None},
                    {"jsonrpc": "2.0", "id": 18, "method": "tools/list", "params": None}]
        proc = subprocess.run([sys.executable, "-B", str(APP / "peer.py"), "codex", "mcp"],
                              input="".join(json.dumps(r) + "\n" for r in requests),
                              text=True, capture_output=True, check=True, timeout=4,
                              env={**os.environ, "TONGXI_PORT": str(port)})
        ping, catalog = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 17, "result": {}})
        self.assertEqual(catalog["id"], 18)
        self.assertTrue({"stop_turn", "retry_turn"} <= {t["name"] for t in catalog["result"]["tools"]})

    def test_concurrent_first_binding_is_atomic(self):
        hub = self.hub()
        room_id = hub.submit({"message": "开始", "request_id": "seed", "note": True})["room_id"]
        barrier = threading.Barrier(2)

        def bind(directory):
            barrier.wait(3)
            try:
                return hub.submit({"message": "在项目中继续", "room_id": room_id, "workspace": directory,
                                   "request_id": directory, "note": True})["workspace"]
            except rooms.Problem:
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(bind, [str(APP), str(self.root)]))
        self.assertEqual([r for r in results if r], [hub.room(room_id)["workspace"]])
        self.assertEqual(len(hub.room(room_id)["turns"]), 2)

    def test_old_steps_and_retry_keep_original_directory(self):
        hub = self.hub()
        old = hub.submit({"message": "最初的三方讨论，请最后总结", "request_id": "old"})
        entered, resume = threading.Event(), threading.Event()
        directories = []

        def reply(_invocation, actor, prompt, cwd):
            directories.append(cwd)
            if len(directories) == 1:
                entered.set()
                if not resume.wait(4):
                    raise RuntimeError("test timed out")
            if len(directories) == 2:
                raise RuntimeError("step interrupted")
            return actor + " 已答"

        with patch.object(rooms.Invocation, "run", reply), ThreadPoolExecutor(1) as executor:
            worker = executor.submit(hub.work, old["room_id"])
            try:
                self.assertTrue(entered.wait(3))
                hub.submit({"message": "结合项目追问", "actor": "codex", "room_id": old["room_id"],
                            "workspace": str(APP), "request_id": "new"})
            finally:
                resume.set()
            worker.result(5)
            self.assertEqual((hub.turn(old["id"])["status"], hub.turn(old["id"])["step"]), ("failed", 1))
            hub.change_turn(old["id"], "retry")
            hub.work(old["room_id"])
        empty = str(hub.empty_workspace)
        self.assertEqual(directories, [empty, empty, str(APP), empty, empty])
        self.assertEqual(len(hub.turn(old["id"])["messages"]), 4)

    def test_context_starts_after_queued_replies_and_survives_restart(self):
        hub = rooms.Rooms()
        try:
            hub.schedule = lambda room: None
            for key in ("agy", "codex"):
                hub.registry.register(key, None, ["/bin/cat"])
            base = {"actor": "codex", "target": "agy"}
            old = hub.submit({**base, "message": "旧问题", "request_id": "old"})
            hub.change_turn(old["id"], "stop")
            base["room_id"] = old["room_id"]
            hub.submit({**base, "message": "排队在前", "background": "前一轮材料", "request_id": "ahead"})
            background = "  上次由 @Cursor 主持。\n最后总结。\n"
            current = hub.submit({**base, "message": "本轮问题", "background": background, "request_id": "now"})
            with patch.object(rooms.Invocation, "run", side_effect=["排队期间的答复", RuntimeError("中断")]):
                hub.work(old["room_id"])
            self.assertEqual(hub.turn(current["id"])["status"], "failed")
        finally:
            hub.shutdown()
            hub.db.close()
        resumed = self.hub()
        with patch.object(rooms.Invocation, "run", side_effect=["补回的旧答复", "完成"]) as run:
            for turn in (old, current):
                resumed.change_turn(turn["id"], "retry")
                resumed.work(turn["room_id"])
                self.assertEqual(resumed.turn(turn["id"])["status"], "done")
        prompt = run.call_args.args[1]
        self.assertIn("排队期间的答复", prompt)
        self.assertNotIn("补回的旧答复", prompt)
        self.assertEqual(resumed.turn(current["id"])["messages"][0]["background"], background)
        transcript = json.loads(prompt.splitlines()[-1])
        self.assertEqual([message["背景"] for message in transcript if "背景" in message],
                         ["前一轮材料", background])

    def test_v1_migration_survives_reopening(self):
        db = sqlite3.connect(self.root / "rooms.sqlite3")
        db.executescript("""
            CREATE TABLE rooms(id TEXT PRIMARY KEY,title TEXT,workspace TEXT,created INTEGER,updated INTEGER);
            CREATE TABLE turns(id INTEGER PRIMARY KEY,token TEXT UNIQUE,room_id TEXT,plan TEXT,
                               step INTEGER,status TEXT,error TEXT,created INTEGER);
            CREATE TABLE messages(id INTEGER PRIMARY KEY,turn_id INTEGER,actor TEXT,body TEXT,created INTEGER);
            INSERT INTO rooms VALUES('r1','old','',1,1),('r2','bound','/old/project',1,1);
            INSERT INTO turns VALUES(1,'a','r1','[]',0,'done','',1),(2,'b','r2','[]',0,'done','',1);
            INSERT INTO messages VALUES(1,1,'codex','旧记录',1);
        """)
        db.close()
        for _ in range(2):
            hub = rooms.Rooms()
            try:
                self.assertEqual(hub.turn(1)["workspace"], "")
                self.assertEqual(hub.turn(2)["workspace"], "/old/project")
                old = hub.turn(1)["messages"][0]
                self.assertNotIn("background", old)
                self.assertNotIn("input_notice", old)
                self.assertEqual((old["body"], old["model"], old["model_source"]), ("旧记录", "", ""))
                hub.submit({"message": "补充", "note": True, "room_id": "r1",
                            "workspace": str(APP), "request_id": "follow"})
            finally:
                hub.shutdown()
                hub.db.close()

    def serve(self, hub):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.rooms = hub
        port = httpd.server_port
        self.resources.enter_context(patch.object(server, "PORT", port))
        self.resources.callback(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.resources.callback(httpd.shutdown)
        return port

    def test_sse_resume_replaces_partial_text_and_commits_once(self):
        hub = self.hub()
        port = self.serve(hub)
        turn = hub.submit({"message": "问题", "participants": ["agy", "codex"], "request_id": "sse"})

        def connect():
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            self.resources.callback(client.close)
            client.request("GET", "/api/events?room=" + turn["room_id"])
            resp = self.resources.enter_context(client.getresponse())
            self.assertEqual(resp.headers.get_content_type(), "text/event-stream")
            self.assertTrue(resp.readline().startswith(b"retry:"))
            self.assertEqual(resp.readline(), b"\n")
            return resp

        def read(resp, kind):
            self.assertEqual(resp.readline(), f"event: {kind}\n".encode())
            line = resp.readline()
            self.assertTrue(line.startswith(b"data: "))
            self.assertEqual(resp.readline(), b"\n")
            return json.loads(line[6:])

        def run(inv, actor, prompt, cwd):
            self.assertEqual(actor, "agy")
            first = connect()
            self.assertEqual(read(first, "snapshot")["drafts"], [])
            inv.progress("正在", "example")
            delta = read(first, "delta")
            self.assertEqual(delta["turn"], turn["id"])
            self.assertEqual(delta["changes"][0]["body"], "正在")
            first.close()
            inv.progress("正在起草", "example")
            self.assertEqual(len(hub.turn(turn["id"])["messages"]), 1)
            self.assertEqual(next(hub.events(""))[1]["drafts"], [])
            resumed = connect()
            streams.append(resumed)
            draft, = read(resumed, "snapshot")["drafts"]
            self.assertEqual((draft["actor"], draft["body"], draft["model"]), ("agy", "正在起草", "example"))
            inv.progress("正在起草中", "example")
            self.assertEqual(read(resumed, "delta")["changes"][0]["body"], "中")
            inv.progress("完成\n[[PP:EN", "example")
            reset, = read(resumed, "delta")["changes"]
            self.assertTrue(reset["reset"])
            self.assertEqual(reset["body"], "完成")
            return "完成\n[[PP:END]]"

        streams = []
        with patch.object(rooms.Invocation, "run", run):
            hub.work(turn["room_id"])
        final = read(streams[0], "snapshot")
        self.assertEqual(final["drafts"], [])
        stored, = final["room"]["turns"]
        self.assertEqual(stored["status"], "done")
        self.assertEqual([m["body"] for m in stored["messages"]], ["问题", "完成"])

    def test_web_and_http_follow_the_original_pair_without_adding_a_default_agent(self):
        hub = self.hub()
        hub.registry.register("guest", "助手", ["/bin/echo"])
        initial = hub.submit({"message": "邀请", "actor": "codex", "target": "guest", "request_id": "a"})
        room = initial["room_id"]
        hub.submit({"message": "记录", "note": True, "room_id": room, "request_id": "note"})
        self.assertEqual(hub.room(room)["participants"], ["codex", "guest"])
        follow = hub.submit({"message": "继续", "room_id": room, "request_id": "b"})
        self.assertEqual(follow["participants"], ["codex", "guest"])
        self.assertNotIn("agy", follow["actors"])
        for i, bad in enumerate([{"note": "false"}, {"room_id": []}, {"workspace": {}},
                                 {"note": True, "target": "codex"}]):
            with self.assertRaises(rooms.Problem):
                hub.submit({"message": "不生效", "room_id": room, "request_id": str(i), **bad})
        self.assertEqual(hub.turn(follow["id"])["status"], "queued")

    def test_unrelated_sse_updates_only_send_rooms_and_history_cost_is_constant_in_queries(self):
        hub = self.hub()
        turn = hub.submit({"message": "开始", "note": True, "request_id": "a"})
        for i in range(30):
            hub.submit({"message": str(i), "note": True, "room_id": turn["room_id"], "request_id": str(i)})
        statements = []
        hub.db.set_trace_callback(statements.append)
        try:
            history = hub.room(turn["room_id"])["turns"]
        finally:
            hub.db.set_trace_callback(None)
        self.assertLessEqual(len(statements), 3)
        self.assertEqual([t["messages"][0]["body"] for t in history], ["开始", *map(str, range(30))])
        events = hub.events(turn["room_id"], heartbeat=.01)
        self.assertEqual(next(events)[0], "snapshot")
        hub.submit({"message": "别的房间", "note": True, "request_id": "other"})
        kind, data = next(events)
        self.assertEqual((kind, list(data)), ("rooms", ["rooms"]))
        hub.submit({"message": "新发言", "room_id": turn["room_id"], "note": True, "request_id": "new"})
        hub.submit({"message": "又一个房间", "note": True, "request_id": "more"})
        kind, data = next(events)
        self.assertEqual(kind, "snapshot")
        self.assertEqual(data["room"]["turns"][-1]["messages"][0]["body"], "新发言")

    def test_missing_turn_returns_permanent_error_to_mcp(self):
        port = self.serve(self.hub())
        with patch.object(local, "PORT", port):
            frame = peer.rpc("codex", {"id": 3, "method": "tools/call", "params": {
                "name": "wait_for_reply", "arguments": {"turn_id": 999}}})
        self.assertTrue(frame["result"]["isError"])
        payload = json.loads(frame["result"]["content"][0]["text"])
        self.assertEqual((payload["http_status"], payload["phase"]), (404, "rejected"))
        self.assertNotIn("next", payload)

    def test_mcp_cancel_detaches_and_stop_retries_same_turn(self):
        hub = self.hub()
        port = self.serve(hub)
        wait_entered, wait_left = threading.Event(), threading.Event()
        real_turn = hub.turn

        def tracked(turn_id, wait=0, disconnected=None):
            if wait:
                wait_entered.set()
            try:
                return real_turn(turn_id, wait, disconnected)
            finally:
                if wait:
                    wait_left.set()

        hub.turn = tracked
        env = {**os.environ, "TONGXI_PORT": str(port)}
        env.pop("TONGXI_RESPONDER", None)
        proc = subprocess.Popen([sys.executable, "-B", str(APP / "peer.py"), "codex", "mcp"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        replies = queue.Queue()

        def receive():
            for line in proc.stdout:
                replies.put(json.loads(line))

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()

        def send(msg):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
            proc.stdin.flush()

        def tool(id_, name, **args):
            send({"id": id_, "method": "tools/call", "params": {"name": name, "arguments": args}})

        def decoded(frame):
            return json.loads(frame["result"]["content"][0]["text"])

        try:
            turn = hub.submit({"message": "第一问", "actor": "codex", "request_id": "a"})
            tool(1, "wait_for_reply", turn_id=turn["id"])
            self.assertTrue(wait_entered.wait(3))
            send({"method": "notifications/cancelled", "params": {"requestId": 1}})
            send({"id": 2, "method": "ping"})
            self.assertEqual(replies.get(timeout=3)["id"], 2)
            self.assertTrue(wait_left.wait(3), "server retained a disconnected observer")
            with patch.object(rooms.Invocation, "run", return_value="仍然送达"):
                hub.work(turn["room_id"])
            self.assertEqual(real_turn(turn["id"])["messages"][-1]["body"], "仍然送达")

            wait_entered.clear()
            tool(3, "ask_peer", message="第二问", room_id=turn["room_id"])
            self.assertTrue(wait_entered.wait(3))
            target = hub.room(turn["room_id"])["turns"][-1]["id"]
            tool(4, "stop_turn", turn_id=target)
            frames = [replies.get(timeout=3), replies.get(timeout=3)]
            self.assertEqual({frame["id"] for frame in frames}, {3, 4})
            self.assertTrue(all(decoded(f)["status"] == "stopped" for f in frames))
            tool(5, "retry_turn", turn_id=target)
            retry = decoded(replies.get(timeout=3))
            self.assertEqual((retry["turn_id"], retry["speaker"], retry["phase"]), (target, "agy", "queued"))
            self.assertIn("seconds_since_submission", retry)
            with patch.object(rooms.Invocation, "run", return_value="已恢复"):
                hub.work(turn["room_id"])
            tool(6, "wait_for_reply", turn_id=target)
            self.assertEqual(decoded(replies.get(timeout=3))["reply"], "已恢复")

            wait_entered.clear()
            wait_left.clear()
            tool(7, "ask_peer", message="宿主退出", room_id=turn["room_id"])
            self.assertTrue(wait_entered.wait(3))
            proc.stdin.close()
            proc.wait(timeout=3)
            self.assertTrue(wait_left.wait(3), "host EOF retained a server-side observer")
            with patch.object(rooms.Invocation, "run", return_value="可从新会话取回"):
                hub.work(turn["room_id"])
            self.assertEqual(hub.room(turn["room_id"])["turns"][-1]["messages"][-1]["body"], "可从新会话取回")
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=4)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                reader.join(2)
                proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
