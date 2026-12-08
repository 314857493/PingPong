"""Regressions for local registration, named routing and archived participants."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import rooms


class RegisteredAgents(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(rooms, "DATA", self.root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: self.root))
        self.hub = rooms.Rooms()
        stack.callback(self.hub.db.close)
        stack.callback(self.hub.shutdown)
        self.hub.schedule = lambda room_id: None

    def manage(self, *args, ok=True):
        env = {**os.environ, "TONGXI_DATA_DIR": str(self.root), "TONGXI_PORT": "0"}
        run = subprocess.run([sys.executable, "-B", str(APP / "peer.py"), "agents", *args],
                             env=env, capture_output=True, text=True, timeout=4)
        self.assertEqual(run.returncode == 0, ok, run.stderr)
        return run.stdout

    def test_cli_membership_and_plain_text_process(self):
        before = self.hub.version()
        sample = ("import json, os, sys; from pathlib import Path; "
                  "print(json.dumps([sys.argv[1:],Path.cwd().name,os.environ['TONGXI_RESPONDER'],sys.stdin.read()]))")
        self.manage("add", "reviewer", "--name", "项目评审", "--", sys.executable, "-c", sample, "two words", "--final")
        listed = self.hub.list_agents()
        self.assertEqual(listed[-1], {"id": "reviewer", "name": "项目评审", "available": True})
        self.assertNotEqual(self.hub.snapshot("", before, 0)["revision"], before)
        turn = self.hub.submit({"actor": "codex", "target": "reviewer", "message": "检查接口",
                                "workspace": str(self.root), "request_id": "q"})
        self.hub.work(turn["room_id"])
        reply = self.hub.turn(turn["id"])
        self.assertEqual(reply["status"], "done", reply["error"])
        msg = reply["messages"][-1]
        self.assertEqual(msg["actor"], "reviewer")
        argv, cwd, responder, prompt = json.loads(msg["body"])
        self.assertEqual((argv, cwd, responder), (["two words", "--final"], self.root.name, "1"))
        self.assertIn("你是 项目评审", prompt)
        self.assertIn("检查接口", prompt)
        self.manage("remove", "reviewer")
        self.assertEqual(len(self.hub.list_agents()), 2)
        self.assertEqual(self.hub.list_agents(True)[-1], {"id": "reviewer", "name": "项目评审", "available": False})
        self.assertEqual(self.hub.room(turn["room_id"])["turns"][0]["messages"][-1], msg)

    def test_named_partners_followups_and_replays(self):
        self.manage("add", "reviewer", "--", "/bin/cat")
        self.manage("add", "scribe", "--", "/bin/cat")
        old = {"actor": "codex", "message": "讨论扩展", "target": "reviewer", "request_id": "a"}
        start = self.hub.submit(old)
        room = start["room_id"]

        def ask(sender, key, **extra):
            return self.hub.submit({"actor": sender, "message": "接着讨论", "room_id": room,
                                    "request_id": key, **extra})

        self.assertEqual(ask("reviewer", "b")["actors"], ["codex"])
        self.assertEqual(ask("reviewer", "c", target="agy")["actors"], ["agy"])
        self.assertEqual(ask("codex", "d")["actors"], ["reviewer"])
        self.assertEqual(ask("codex", "e", target="scribe")["actors"], ["scribe"])
        self.assertEqual(ask("codex", "d")["actors"], ["reviewer"])
        self.assertEqual(ask("you", "f", first="reviewer", target="scribe")["actors"], ["reviewer", "scribe", "reviewer"])
        self.assertEqual(ask("scribe", "g")["actors"], ["reviewer"])
        for invalid in ({"target": "codex"}, {"target": "missing"}, {"target": "you"}):
            with self.assertRaises(rooms.Problem):
                ask("codex", "bad", **invalid)
        with self.assertRaises(rooms.Problem) as conflict:
            self.hub.submit({**old, "target": "scribe"})
        self.assertEqual(conflict.exception.status, 409)
        self.manage("remove", "reviewer")
        self.assertEqual(self.hub.submit(old)["id"], start["id"])
        with self.assertRaises(rooms.Problem):
            ask("codex", "missing", target="reviewer")
        self.assertEqual(self.hub.submit({"actor": "codex", "message": "新话题", "request_id": "new"})["actors"], ["agy"])

    def test_registration_validation_and_retry_after_reinstall(self):
        self.manage("add", "codex", "--", "/bin/cat", ok=False)
        self.manage("add", "not an id", "--", "/bin/cat", ok=False)
        self.manage("add", "missing", "--", str(self.root / "absent"), ok=False)
        self.manage("add", "reviewer", "--", "/bin/cat")
        turn = self.hub.submit({"actor": "agy", "target": "reviewer", "request_id": "q", "message": "等回复"})
        self.manage("remove", "reviewer")
        self.hub.work(turn["room_id"])
        self.assertEqual(self.hub.turn(turn["id"])["status"], "failed")
        self.manage("add", "reviewer", "--", sys.executable, "-c", "print('恢复成功')")
        self.hub.change_turn(turn["id"], "retry")
        self.hub.work(turn["room_id"])
        self.assertEqual(self.hub.turn(turn["id"])["messages"][-1]["body"], "恢复成功")


if __name__ == "__main__":
    unittest.main()
