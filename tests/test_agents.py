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
import adapters
import rooms
from adapters import ADAPTERS
from agents import prompt_for
from registry import Registry


class RegisteredAgents(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(rooms, "DATA", self.root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: self.root))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for key in ("agy", "codex"):
            (self.bin / key).symlink_to("/bin/cat")
        stack.enter_context(patch.dict(os.environ, HOME=str(self.root), PATH=str(self.bin)))
        stack.enter_context(patch.object(ADAPTERS["dsh"], "desktop", self.root / "desktop"))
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

    def test_every_adapter_can_be_discovered_removed_and_restored(self):
        for adapter in ADAPTERS.values():
            path = self.bin / adapter.binary
            if not path.exists():
                path.symlink_to("/bin/cat")
        catalog = self.hub.list_agents()
        self.assertEqual([entry["id"] for entry in catalog], list(ADAPTERS))
        for key, adapter in ADAPTERS.items():
            with self.subTest(key=key):
                self.hub.registry.remove(key)
                other = Registry(self.hub.db)
                self.assertIsNone(other.all()[key].command)
                self.assertNotIn(key, [agent["id"] for agent in self.hub.list_agents()])
                other.register(key, None, [])
                restored = self.hub.registry.all()[key]
                self.assertEqual(restored.command, (str(self.bin / adapter.binary),))
                self.assertIs(restored.adapter, adapter)
        self.assertEqual(self.hub.list_agents(), catalog)

    def test_package_can_load_a_new_adapter_without_any_of_the_shipped_ones(self):
        plugins = self.root / "plugins"
        plugins.mkdir()
        (plugins / "broken.py").write_text('raise ImportError("missing dependency")')
        (plugins / "example.py").write_text("""
from ._base import Adapter

class Example(Adapter):
    id = "example"
    name = "Example"
    binary = "example-cli"

    def prepare(self, command, prompt, workspace, progress):
        return super().prepare([*command, "new adapter"], prompt, workspace, progress)

adapter = Example()
""")
        (self.bin / "example-cli").symlink_to("/bin/echo")
        self.addCleanup(sys.modules.pop, "adapters.example", None)
        with patch.object(adapters, "__path__", [str(plugins)]), self.assertLogs(level="WARNING"):
            loaded = adapters.load_adapters()
        with patch.dict(ADAPTERS, loaded, clear=True):
            self.assertEqual(self.hub.list_agents(), [{"id": "example", "name": "Example", "available": True}])
            turn = self.hub.submit({"message": "讨论", "request_id": "plugin"})
            self.hub.work(turn["room_id"])
            self.assertEqual(self.hub.turn(turn["id"])["messages"][-1]["body"], "new adapter")

    def test_replacing_a_known_id_uses_the_registered_protocol_and_keeps_history(self):
        self.manage("add", "codex", "--name", "本机助手", "--", "/bin/echo", "普通文本")
        turn = self.hub.submit({"message": "看看", "participants": ["codex"], "request_id": "override"})
        self.hub.work(turn["room_id"])
        reply = self.hub.turn(turn["id"])["messages"][-1]
        self.assertEqual((reply["actor"], reply["body"]), ("codex", "普通文本"))
        self.manage("remove", "codex")
        self.assertIsNone(self.hub.registry.all()["codex"].command)
        self.assertEqual(self.hub.registry.all()["codex"].name, "本机助手")
        self.manage("add", "codex")
        self.assertEqual(self.hub.registry.all()["codex"].command, (str(self.bin / "codex"),))
        self.assertEqual(self.hub.turn(turn["id"])["messages"][-1], reply)

    def test_discovery_preserves_the_adapter_even_when_the_launcher_is_a_wrapper(self):
        plugin = ADAPTERS["codex"]
        with patch.object(plugin, "discover", return_value=("/bin/echo", "wrapper")):
            agent = self.hub.registry.all()["codex"]
            self.assertIs(agent.adapter, plugin)
            self.assertEqual(agent.public()["icon"], "/icons/codex.png")

    def test_failed_discovery_only_disables_its_own_adapter(self):
        self.hub.registry.register("other", "助手", ["/bin/echo"])
        with patch.object(ADAPTERS["agy"], "discover", side_effect=OSError("offline")), \
                self.assertLogs(level="WARNING"):
            self.assertEqual([a["id"] for a in self.hub.list_agents()], ["codex", "other"])
        self.assertIn("agy", [a["id"] for a in self.hub.list_agents()])

    def test_plugin_exception_does_not_block_subsequent_turns_or_lose_partial_results(self):
        self.hub.registry.register("other", "助手", ["/bin/echo", "已完成"])
        first = self.hub.submit({"actor": "agy", "message": "请各自给意见", "request_id": "p",
                                 "participants": ["codex", "other"]})
        second = self.hub.submit({"actor": "agy", "message": "追问", "room_id": first["room_id"],
                                  "target": "other", "request_id": "q"})
        with patch.object(ADAPTERS["codex"], "prepare", side_effect=TypeError("broken")):
            self.hub.work(first["room_id"])
        failed = self.hub.turn(first["id"])
        self.assertEqual((failed["status"], failed["step"]), ("failed", 1))
        self.assertIn("codex", failed["error"])
        self.assertEqual(self.hub.turn(second["id"])["status"], "done")
        self.assertFalse(self.hub.scheduler.ready)
        self.assertFalse(self.hub.scheduler.batches)
        self.hub.change_turn(first["id"], "retry")
        with patch.object(ADAPTERS["codex"], "prepare", side_effect=RuntimeError()):
            self.hub.work(first["room_id"])
        self.assertEqual(self.hub.turn(first["id"])["status"], "failed")
        self.hub.registry.register("codex", "恢复", ["/bin/echo", "补充"])
        self.hub.change_turn(first["id"], "retry")
        self.hub.work(first["room_id"])
        self.assertEqual([m["body"] for m in self.hub.turn(first["id"])["messages"][1:]], ["已完成", "补充"])

    def test_file_changes_refresh_open_pages_and_preserve_a_manual_registration(self):
        command = self.bin / "custom"
        command.symlink_to("/bin/echo")
        self.hub.registry.register("helper", "助手", [str(command), "回答"])
        events = self.hub.events("", heartbeat=.005)

        def active():
            kind, data = next(events)
            self.assertEqual(kind, "snapshot")
            return [a["id"] for a in data["agents"] if a["available"]]

        self.assertEqual(active(), ["agy", "codex", "helper"])
        command.rename(self.bin / "claude")
        self.assertEqual(active(), ["agy", "codex", "cc"])
        (self.bin / "claude").rename(command)
        self.assertEqual(active(), ["agy", "codex", "helper"])
        self.assertEqual(self.hub.registry.all()["helper"].command[-1], "回答")

    def test_zero_one_and_custom_only_agents(self):
        for key in ("agy", "codex"):
            self.hub.registry.remove(key)
        self.assertEqual(self.hub.list_agents(), [])
        with self.assertRaisesRegex(rooms.Problem, "没有可用"):
            self.hub.submit({"message": "问题", "request_id": "empty"})
        self.hub.registry.register("alpha", "甲", ["/bin/echo", "甲的意见"])
        turn = self.hub.submit({"message": "问题", "request_id": "one"})
        self.assertEqual(turn["actors"], ["alpha"])
        with self.assertRaisesRegex(rooms.Problem, "没有其他"):
            self.hub.submit({"actor": "alpha", "message": "请帮忙", "request_id": "self"})
        self.hub.registry.register("beta", "乙", ["/bin/echo", "乙的意见"])
        invite = {"actor": "alpha", "message": "请帮忙", "request_id": "two"}
        pair = self.hub.submit(invite)
        self.assertEqual(pair["actors"], ["beta"])
        self.hub.work(pair["room_id"])
        self.assertEqual(self.hub.turn(pair["id"])["messages"][-1]["body"], "乙的意见")
        self.hub.registry.remove("beta")
        self.hub.registry.register("gamma", "丙", ["/bin/echo", "丙的意见"])
        self.assertEqual(self.hub.submit(invite)["id"], pair["id"])
        with self.assertRaises(rooms.Problem):
            self.hub.submit({**invite, "room_id": pair["room_id"], "request_id": "follow"})
        with self.assertRaises(rooms.Problem):
            self.hub.submit({"message": "@beta 再看看", "request_id": "missing"})
        self.assertEqual(self.hub.submit({**invite, "request_id": "new"})["actors"], ["gamma"])

    def test_group_followup_excludes_removed_members_but_keeps_original_receipt(self):
        self.hub.registry.register("other", "助手", ["/bin/cat"])
        group = {"actor": "agy", "participants": ["agy", "codex", "other"],
                 "message": "讨论", "request_id": "original"}
        turn = self.hub.submit(group)
        self.hub.registry.remove("codex")
        follow = self.hub.submit({"actor": "agy", "room_id": turn["room_id"],
                                  "message": "继续讨论", "request_id": "follow"})
        self.assertEqual(follow["actors"], ["agy", "other"])
        self.assertEqual(self.hub.submit(group)["participants"], group["participants"])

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
        self.assertEqual(ask("you", "f", first="reviewer", target="scribe")["actors"], ["reviewer", "scribe"])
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
        self.manage("add", "you", "--", "/bin/cat", ok=False)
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

    def test_group_exchange_reads_earlier_speakers_and_resumes(self):
        for key in ("reviewer", "scribe"):
            self.manage("add", key, "--", "/bin/cat")
        members = ["codex", "reviewer", "agy", "scribe"]
        payload = {"actor": "codex", "participants": members, "request_id": "group", "message": "比较方案，最后总结"}
        turn = self.hub.submit(payload)
        plan = members + ["codex"]
        self.assertEqual(turn["actors"], members)
        heard = []
        interrupted = []

        def reply(invocation, actor, prompt, cwd):
            log = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])
            self.assertEqual([m["内容"] for m in log], [payload["message"], *heard])
            if actor == "scribe" and not interrupted:
                interrupted.append(actor)
                raise RuntimeError("中途退出")
            self.assertEqual("给出结论" in prompt, len(heard) == len(plan) - 1)
            heard.append(f"{actor} 的第 {len(heard) + 1} 条意见")
            return heard[-1]

        room = turn["room_id"]
        with patch.object(rooms.Invocation, "run", reply):
            self.hub.work(room)
            self.assertEqual((self.hub.turn(turn["id"])["status"], self.hub.turn(turn["id"])["step"]), ("failed", 3))
            self.hub.change_turn(turn["id"], "retry")
            self.hub.work(room)
        done = self.hub.turn(turn["id"])
        self.assertEqual((done["status"], [m["actor"] for m in done["messages"][1:]]), ("done", plan))
        self.assertTrue(done["summary"])
        self.assertEqual(self.hub.submit(payload)["id"], done["id"])
        follow = {"actor": "reviewer", "room_id": room, "message": "继续", "request_id": "follow"}
        self.assertEqual(self.hub.submit(follow)["actors"], members)
        self.assertEqual(self.hub.submit({**follow, "target": "agy", "request_id": "one"})["actors"], ["agy"])
        self.assertEqual(self.hub.submit(follow)["actors"], members)
        with self.assertRaises(rooms.Problem) as conflict:
            self.hub.submit({**payload, "participants": list(reversed(members))})
        self.assertEqual(conflict.exception.status, 409)

    def test_group_membership_validation_and_small_groups(self):
        def submit(members, **extra):
            return self.hub.submit({"message": "讨论", "request_id": "form-" + str(members),
                                    "participants": members, **extra})

        for invalid in ([], ["agy", "agy"], ["you", "agy"], ["missing"], ["agy", {}], "agy"):
            with self.assertRaises(rooms.Problem):
                submit(invalid)
        with self.assertRaises(rooms.Problem):
            submit(["agy", "codex"], target="agy")
        self.assertEqual(submit(["agy"])["actors"], ["agy"])
        self.assertEqual(submit(["codex", "agy"])["actors"], ["codex", "agy"])

    def test_group_context_preserves_the_question_and_each_recent_voice(self):
        question = "请大家评审。" + "题" * 31000
        transcript = [{"turn_id": 1, "actor": actor, "body": body} for actor, body in
                      [("you", question), ("agy", "甲" * 40000), ("codex", "乙" * 40000), ("cc", "丙" * 40000)]]
        prompt = prompt_for("agy", transcript, "close", self.hub.registry.all(), speakers=["agy", "codex", "cc"])
        items = json.loads(prompt.split("以下为讨论记录，按先后排列。\n")[1])
        self.assertEqual(items[0], {"发言人": "用户", "内容": question})
        self.assertEqual([item["发言人"] for item in items[1:]], ["agy", "Codex", "Claude Code"])
        self.assertLessEqual(sum(len(item["内容"]) for item in items), 48000)


if __name__ == "__main__":
    unittest.main()
