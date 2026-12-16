"""Real subprocess handoff using isolated rooms and disposable local commands."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peer
import rooms
from adapters import ADAPTERS
from handoff import MAX_BYTES, MAX_FILES, MAX_INPUT_BYTES, split_delivery


def step(agent, output, task="交付完整结果"):
    return {"agent": agent, "task": task, "output": output}


class RoomHandoffs(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.project = root / "source"
        self.project.mkdir()
        self.source = self.project / "orders.py"
        self.source.write_bytes(b"OLD\r\n")
        stack.enter_context(patch.object(rooms, "DATA", root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: root))
        stack.enter_context(patch.dict(os.environ, HOME=str(root), PATH=str(root)))
        self.hub = self.open()
        for name in ("alpha", "beta", "gamma", "delta"):
            self.hub.registry.register(name, name, ["/bin/echo", name])

    def open(self):
        hub = rooms.Rooms()
        hub.schedule = lambda room: None
        self.addCleanup(self.close, hub)
        return hub

    @staticmethod
    def close(hub):
        if not hub.bus.closing:
            hub.shutdown()
            hub.db.close()

    def submit(self, **fields):
        return self.hub.submit({"message": "评审", "request_id": "r", **fields})

    def work(self, turn):
        self.hub.work(turn["room_id"])
        return self.hub.turn(turn["id"])

    def contents(self, meta):
        return self.hub.read_room_file(meta["room_id"], meta["id"])["content"]

    def script(self, actor, text):
        script = "import sys,json\nfrom pathlib import Path\nprompt=sys.stdin.read()\n" + text
        self.hub.registry.register(actor, actor, [sys.executable, "-B", "-c", script])

    def test_chain_file_and_text_delivery_and_same_agent_again(self):
        self.script("alpha", """
m=json.loads(Path('manifest.json').read_text())
assert "OLD" in prompt
assert Path("in/orders.py").read_bytes()==b"OLD\\r\\n"
if m['task']=='第一步':
    Path("in/orders.py").write_text("private scratch")
    print('边界问题')
else:
    assert Path('in/review.md').read_text()=='边界问题'
    print("已经修改\\n[[PP:FILE]]\\nNEW\\n[[PP:END_FILE]]")
""")
        self.script("beta", """
assert Path('in/orders.py').read_bytes()==b'NEW\\n'
assert Path('in/review.md').read_text()=='边界问题'
Path('out/tests/test.py').write_text("checked")
print('完成')
""")
        args = dict(workspace=str(self.project), files=[{"path": "orders.py"}],
                    steps=[step("alpha", "review.md", "第一步"), step("alpha", "orders.py"),
                           step("beta", "tests/test.py")])
        turn = self.submit(**args)
        self.source.write_text("未提交的新改动")
        result = self.work(turn)
        self.assertEqual((result["status"], result["step"]), ("done", 3), result)
        self.assertEqual(result["actors"], ["alpha", "alpha", "beta"])
        self.assertEqual(self.hub.room(turn["room_id"])["turns"], [result])
        self.assertEqual(self.hub.message_page(turn["room_id"], 20)["messages"][2]["files"],
                         result["messages"][2]["files"])
        self.assertEqual(self.source.read_text(), "未提交的新改动")
        self.assertFalse(list((self.root / "runs").rglob("manifest.json")))
        receipt = peer.result_view(result)
        self.assertEqual(receipt["handoff"], {"completed": 3, "total": 3})
        files = receipt["files"]
        self.assertEqual([self.contents(f) for f in files], ["OLD\r\n", "边界问题", "NEW\n", "checked"])
        self.assertEqual((files[2]["parent_id"], files[2]["version"]), (files[0]["id"], 2))
        self.assertNotIn("NEW", json.dumps(receipt))
        self.source.unlink()
        self.assertEqual(self.submit(**args), result)
        for changed in ({"files": ["other"]}, {"steps": [step("beta", "review.md")]}):
            with self.assertRaises(rooms.Problem) as conflict:
                self.submit(**{**args, **changed})
            self.assertEqual(conflict.exception.status, 409)

    def test_all_builtin_adapters_chain_through_read_only_file_envelopes(self):
        script = r'''
import json, sys
from pathlib import Path
def emit(**event):
    print(json.dumps(event), flush=True)
if "/model" in sys.argv:
    emit(command=dict(name="model", data=dict(id="fixture")))
    sys.exit()
config = json.loads(Path("manifest.json").read_text())
agent = config["agent"]
assert not list(Path("out").iterdir())
text = Path("in/chain.py").read_text().strip()
reply = "已修改\n[[PP:FILE]]\n" + text + " " + agent + "\n[[PP:END_FILE]]"
if agent == "codex":
    assert json.loads(input())["method"] == "initialize"
    emit(id=1, result={})
    assert json.loads(input())["method"] == "initialized"
    params = json.loads(input())["params"]
    assert params["sandbox"] == "read-only" and Path(params["cwd"]) == Path.cwd()
    emit(id=2, result=dict(thread=dict(id="t"), model="fixture"))
    assert "chain.py" in json.loads(input())["params"]["input"][0]["text"]
    emit(id=3, result=dict(turn=dict(id="q")))
    emit(method="item/completed", params=dict(threadId="t", turnId="q", item=dict(type="agentMessage",text=reply)))
    emit(method="turn/completed", params=dict(threadId="t", turn=dict(id="q",status="completed")))
elif agent == "agy":
    assert "--sandbox" in sys.argv and "plan" in sys.argv
    assert "chain.py" in json.loads(input())["message"]["content"]
    emit(event="result", result=dict(status="SUCCESS",response=reply,model="fixture"))
else:
    assert "chain.py" in sys.stdin.read()
    if agent == "dsh":
        assert "read-only" in sys.argv
        emit(type="final", text=reply, model="fixture")
    else:
        assert set(sys.argv[sys.argv.index("--tools")+1].split(",")) == {"Read","Glob","Grep"}
        emit(type="result", subtype="success", result=reply, model="fixture")
'''
        actors = ["agy", "cc", "cursor", "dsh", "codex"]
        for key in actors:
            command = self.root / ADAPTERS[key].binary
            command.write_text("#!" + sys.executable + "\n" + script)
            command.chmod(0o700)
            self.hub.registry.register(key, key, [str(command)])
        turn = self.submit(steps=[step(key, "chain.py") for key in actors],
                           files=[{"path": "chain.py", "content": "start"}])
        result = self.work(turn)
        self.assertEqual(result["status"], "done", result)
        files = peer.result_view(result)["files"]
        self.assertEqual(self.contents(files[-1]), "start agy cc cursor dsh codex\n")
        self.assertEqual([f["parent_id"] for f in files[1: ]], [f["id"] for f in files[: -1]])
        self.assertTrue(all(m["body"] == "已修改" for m in result["messages"][1: ]))

    def test_explicit_inputs_start_a_new_selection_and_output_only_is_valid(self):
        first = self.submit(files=[{"path": "old", "content": "old"}], note=True)
        self.script("alpha", """
assert not Path('in/old').exists()
Path("out/a.py").write_bytes(Path("in/new").read_bytes())
""")
        turn = self.submit(room_id=first["room_id"], request_id="next", steps=[step("alpha", "a.py")],
                           files=[{"path": "new", "content": "new"}])
        result = self.work(turn)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(self.contents(result["messages"][-1]["files"][0]), "new")
        self.script("beta", "print(' '.join(sorted(p.name for p in Path('in').iterdir())))")
        follow = self.work(self.submit(room_id=first["room_id"], request_id="follow", target="beta"))
        self.assertEqual(follow["messages"][-1]["body"], "a.py new")

    def test_broken_output_rolls_back_and_retry_survives_service_restart(self):
        self.script("beta", "Path('out/a.py').write_text('draft')\nsys.exit(3)")
        turn = self.submit(steps=[step("alpha", "report.md"), step("beta", "a.py"), step("gamma", "end.md")])
        room = turn["room_id"]
        failed = self.work(turn)
        self.assertEqual((failed["step"], failed["status"]), (1, "failed"))
        self.assertEqual([f["path"] for f in self.hub.list_room_files(room)["files"]], ["report.md"])
        self.submit(request_id="later", room_id=room, note=True, files=[{"path": "later", "content": "late"}])
        self.close(self.hub)
        self.hub = self.open()
        self.hub.registry.remove("alpha")
        self.script("beta", """
assert Path("in/report.md").read_text()=="alpha"
assert not Path("in/later").exists() and not Path("out/a.py").exists()
Path("out/a.py").write_text("fixed")
print("成功")
""")
        self.hub.change_turn(turn["id"], "retry")
        result = self.work(turn)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual([m["actor"] for m in result["messages"]], ["you", "alpha", "beta", "gamma"])
        self.assertEqual(len(self.hub.list_room_files(room)["files"]), 4)

    def test_four_independent_deliveries_all_reach_summary(self):
        self.script("alpha", """
if Path('in/results').exists():
    reports=sorted(f.read_text() for f in Path('in/results').glob('*/review.md'))
    assert reports==["alpha","beta","delta","gamma"],reports
    print("已收到四份报告")
else:
    print("alpha")
""")
        self.script("delta", "assert not Path('in/results').exists()\nprint('delta')")
        turn = self.submit(participants=["alpha", "beta", "gamma", "delta"], message="请各自评审，最后总结",
                           files=[{"path": "source", "content": "same"}], output="review.md")
        result = self.work(turn)
        self.assertTrue(result["summary"], result)
        files = peer.result_view(result)["files"]
        self.assertEqual(len(files), 6)
        self.assertEqual(self.contents(files[-1]), "已收到四份报告")
        self.assertEqual({f["path"] for f in files[1: -1]},
                         {f"results/{k}/review.md" for k in ("alpha", "beta", "gamma", "delta")})

    def test_no_silent_skip_or_publication_when_required_file_is_missing(self):
        for i, answer in enumerate(("没有文件", "[[PP:FILE]]\ntruncated", "[[PP:PASS]]", "[[PP:FILE]]\n\n[[PP:END_FILE]]")):
            self.hub.registry.register("alpha", "alpha", ["/bin/echo", answer])
            turn = self.submit(request_id=str(i), steps=[step("alpha", "x.py"), step("beta", "check.txt")])
            result = self.work(turn)
            self.assertEqual((result["status"], result["step"]), ("failed", 0))
            self.assertFalse(self.hub.list_room_files(turn["room_id"])["files"])
        turn = self.submit(steps=[step("alpha", "review.md"), step("beta", "b.md")])
        self.hub.registry.remove("alpha")
        self.assertEqual(self.work(turn)["step"], 0)

    def test_attachment_inheritance_and_explicit_pin(self):
        initial = self.submit(files=[{"path": "text", "content": "original"}], note=True)
        version = initial["messages"][0]["files"][0]["id"]
        room = initial["room_id"]
        self.submit(room_id=room, request_id="2", note=True, files=[{"path": "text", "content": "latest"}])
        self.script("alpha", "print(Path('in/text').read_text())")
        follow = self.work(self.submit(room_id=room, request_id="3", target="alpha"))
        self.assertEqual(follow["messages"][-1]["body"], "latest")
        pin = self.work(self.submit(room_id=room, request_id="4", target="alpha", files=[{"id": version}]))
        self.assertEqual(pin["messages"][-1]["body"], "original")
        self.assertEqual(len(self.hub.list_room_files(room)["files"]), 2)

    def test_input_limits_apply_to_submissions_without_blocking_handoffs_or_followups(self):
        paths = [f"src{i:02}.txt" for i in range(MAX_FILES)]
        full = MAX_INPUT_BYTES // MAX_BYTES
        for i, path in enumerate(paths):
            (self.project / path).write_bytes(b"a" * MAX_BYTES if i < full else b"")
        for invalid in (paths + ["orders.py"], paths[:full] + ["orders.py"]):
            with self.assertRaises(rooms.Problem):
                self.submit(workspace=str(self.project), files=invalid, note=True)

        self.script("beta", f"""
manifest=json.loads(Path("manifest.json").read_text())
assert len(manifest["files"])=={MAX_FILES + 1}
assert Path("in/src00.txt").stat().st_size=={MAX_BYTES}
assert Path("in/review.md").read_text()=="alpha"
assert '"partial": true' in prompt
print("已复核")
""")
        turn = self.submit(workspace=str(self.project), files=paths,
                           steps=[step("alpha", "review.md"), step("beta", "check.md")])
        result = self.work(turn)
        self.assertEqual((result["status"], result["step"]), ("done", 2), result["error"])
        self.script("gamma", "print(Path('in/check.md').read_text())")
        follow = self.work(self.submit(room_id=turn["room_id"], request_id="next", target="gamma"))
        self.assertEqual(follow["messages"][-1]["body"], "已复核")

    def test_only_standalone_boundaries_delimit_content_and_preserve_line_endings(self):
        code = 'START, END = "[[PP:FILE]]", "[[PP:END_FILE]]"\r\n'
        report = '修复了 `[[PP:FILE]]` 的识别'
        answer = report + "\r\n[[PP:FILE]]\r\n" + code + "[[PP:END_FILE]]"
        self.assertEqual(split_delivery(answer, "code.py"), (report, code))
        self.assertEqual(split_delivery(report, "review.md"), (report, report))
        for bad in ("[[PP:PASS]]", "[[PP:FILE]]\n不完整", answer + "\n其他", answer + "\n" + answer):
            with self.assertRaises(RuntimeError):
                split_delivery(bad, "review.md")

    def test_cross_room_reference_or_invalid_set_never_interrupts_current_work(self):
        first = self.submit(files=[{"path": "text", "content": "hello"}], note=True)
        other = self.submit(request_id="2", target="alpha")
        file_id = first["messages"][0]["files"][0]["id"]
        for i, files in enumerate(([{"id": file_id}], [{"path": "n", "content": "x"}, {"path": "n", "content": "y"}],
                                  [{"path": "r/x", "content": "ok"}, {"path": "r", "content": "no"}])):
            with self.assertRaises(rooms.Problem):
                self.submit(room_id=other["room_id"], request_id=f"e{i}", files=files, target="alpha")
        self.assertEqual(self.hub.turn(other["id"])["status"], "queued")
        self.assertEqual(len(self.hub.room(other["room_id"])["turns"]), 1)
        with self.assertRaises(rooms.Problem):
            self.hub.read_room_file(other["room_id"], file_id)
        self.assertFalse(self.hub.list_room_files(other["room_id"])["files"])

    def test_conflicting_output_plan_is_rejected_before_interrupt_or_invocation(self):
        pending = self.submit(target="alpha", files=[{"path": "report", "content": "old"}])
        room_id = pending["room_id"]
        for invalid in (
            {"target": "alpha", "output": "report/review.md"},
            {"target": "alpha", "output": "REPORT"},
            {"steps": [step("alpha", "src"), step("beta", "src/test.py")]},
            {"files": [{"path": "results", "content": "input"}], "participants": ["alpha", "beta"],
             "message": "各自评审", "output": "review.md"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(rooms.Problem) as error:
                self.submit(room_id=room_id, request_id="new", **invalid)
            self.assertEqual(error.exception.code, "file_conflict")
        self.assertEqual(self.hub.turn(pending["id"])["status"], "queued")
        self.assertEqual(len(self.hub.room(room_id)["turns"]), 1)
        self.assertEqual(len(self.hub.list_room_files(room_id)["files"]), 1)
        valid = self.submit(room_id=room_id, request_id="new", files=[], target="alpha", output="report/review.md")
        self.assertEqual(self.work(valid)["status"], "done")

    def test_only_requested_regular_utf8_files(self):
        (self.project / "link").symlink_to(self.source)
        (self.project / "other").symlink_to(self.project, target_is_directory=True)
        (self.project / "binary").write_bytes(b"\x00\x01")
        (self.project / "big").write_bytes(b"b" * (MAX_BYTES + 1))
        for name in ("../outside", "/tmp/x", "link", "other/orders.py", "orders.py/..", "binary", "big"):
            with self.subTest(name=name), self.assertRaises(rooms.Problem):
                self.submit(workspace=str(self.project), files=[name], note=True)
        self.assertFalse(self.hub.list_rooms())
        self.script("alpha", "Path('out/result.py').symlink_to(Path('in/orders.py').resolve())\nprint('done')")
        turn = self.submit(workspace=str(self.project), files=["orders.py"], target="alpha", output="result.py")
        self.assertEqual(self.work(turn)["status"], "failed")

    def test_stop_cannot_publish_in_flight_file(self):
        entered, release = threading.Event(), threading.Event()
        def run(inv, actor, prompt, workspace):
            Path(workspace, "out", "answer.py").write_text("provisional")
            entered.set()
            release.wait(3)
            return "old answer"
        turn = self.submit(steps=[step("alpha", "answer.py")])
        try:
            with patch.object(rooms.Invocation, "run", run):
                self.hub.scheduler.schedule(turn["room_id"])
                self.assertTrue(entered.wait(3))
                self.hub.change_turn(turn["id"], "stop")
        finally:
            release.set()
        self.assertEqual(self.work(turn)["status"], "stopped")
        self.assertFalse(self.hub.list_room_files(turn["room_id"])["files"])

    def test_lock_during_file_publication_does_not_repeat_agent(self):
        turn = self.submit(steps=[step("alpha", "out.md")])
        publish = self.hub.repo.files.attach
        tries = []
        def busy(room, message, files):
            publish(room, message, files)
            tries.append(files[0].digest)
            if len(tries) == 1:
                raise sqlite3.OperationalError("database is locked")
        with patch.object(self.hub.repo.files, "attach", busy), patch.object(rooms.Invocation, "run", return_value="answer") as run:
            result = self.work(turn)
        self.assertEqual(result["status"], "done")
        run.assert_called_once()
        self.assertEqual(len(tries), 2)
        self.assertEqual(len(result["messages"]), 2)
        self.assertEqual(len(self.hub.list_room_files(turn["room_id"])["files"]), 1)


if __name__ == "__main__":
    unittest.main()
