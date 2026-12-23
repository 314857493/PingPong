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
from adapters import ADAPTERS, Adapter, Capabilities
from adapters.agy import AgyReply
from errors import HeadlessPermissionDenied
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
    assert "--sandbox" in sys.argv and "--disable-slash-commands" in sys.argv
    settings = json.loads(sys.argv[sys.argv.index("--settings")+1])
    assert settings["agentMode"] == "" and not settings["allowNonWorkspaceAccess"]
    assert set(settings["permissions"]["allow"]) == {
        f"read_file({Path.cwd()/'in'})", f"read_file({Path.cwd()/'manifest.json'})"}
    assert {"command(*)","write_file(*)"} <= set(settings["permissions"]["deny"])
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

    def test_clearing_inputs_never_reopens_the_project_even_on_followup_or_summary(self):
        first = self.submit(note=True, workspace=str(self.project), files=["orders.py"])
        room = first["room_id"]
        for agent in ("alpha", "beta"):
            self.script(agent, """
assert not Path('orders.py').exists()
assert not list(Path('in').iterdir())
assert json.loads(Path('manifest.json').read_text())['files'] == []
assert '原项目只读，路径为' not in prompt
print("空目录")
""")
        initial = self.work(self.submit(request_id="reset", room_id=room, files=[],
                                        participants=["alpha", "beta"], message="各自评审，最后总结"))
        self.assertEqual(initial["status"], "done", initial["error"])
        self.assertEqual([m["body"] for m in initial["messages"][1:]], ["空目录"] * 3)
        self.close(self.hub)
        self.hub = self.open()
        again = self.work(self.submit(request_id="follow", room_id=room, target="alpha"))
        self.assertEqual(again["status"], "done", again["error"])
        self.assertEqual(again["messages"][-1]["input_file_ids"], [])
        self.script("beta", "print(Path('orders.py').read_text())")
        direct = self.work(self.submit(request_id="project", workspace=str(self.project), target="beta"))
        self.assertEqual(direct["messages"][-1]["body"], "OLD")

    def test_room_and_sse_expose_the_effective_selection_including_explicit_empty(self):
        share = self.submit(note=True, files=[{"path": "orders.py", "content": "first"}])
        room = share["room_id"]
        current = [share["messages"][0]["files"][0]["id"]]
        stream = self.hub.events(room, limit=30)
        self.assertEqual(next(stream)[1]["room"]["input_file_ids"], current)
        new = self.submit(note=True, request_id="add", room_id=room,
                          add_files=[{"path": "orders.py", "content": "second"}])
        latest = [new["messages"][0]["files"][0]["id"]]
        self.assertEqual(self.hub.room(room)["input_file_ids"], latest)
        self.assertEqual(next(stream)[1]["room"]["input_file_ids"], latest)
        self.submit(request_id="clear", room_id=room, note=True, files=[])
        self.assertEqual(next(stream)[1]["room"]["input_file_ids"], [])
        self.assertEqual(self.hub.room(room)["input_file_ids"], [])

    def test_empty_selection_stays_isolated_across_poll_batches_and_their_summary(self):
        room_id = self.submit(note=True, workspace=str(self.project), files=["orders.py"])["room_id"]
        seen = []

        def review(inv, actor, prompt, cwd):
            seen.append((actor, prompt, inv.input_file_ids))
            return "报告"

        with patch.object(rooms.Invocation, "run", review):
            result = self.work(self.submit(request_id="cleared", room_id=room_id, files=[],
                                           participants=["alpha", "beta", "gamma", "delta"],
                                           output="report.md", message="各自评审，最后总结"))
        self.assertEqual(result["status"], "done", result["error"])
        self.assertEqual(len(seen), 5)
        self.assertEqual([ids for _, _, ids in seen[:-1]], [[]] * 4)
        self.assertEqual(len(seen[-1][2]), 4)
        for actor, prompt, _ in seen:
            self.assertNotIn(str(self.project), prompt, actor)

    def test_parallel_reports_diff_against_the_same_reviewers_previous_report(self):
        args = dict(participants=["alpha", "beta"], output="review.md", message="各自评审，最后总结")
        first = self.work(self.submit(**args))
        parents = {f["path"]: f["id"] for f in peer.result_view(first)["files"]}
        self.assertEqual(len(parents), 3)
        for actor in args["participants"]:
            self.script(actor, f"print('[[PP:FILE]]\\n{actor} v2\\n[[PP:END_FILE]]')")
        second = self.work(self.submit(room_id=first["room_id"], request_id="new", **args))
        self.assertEqual(second["status"], "done", second["error"])
        actual = {f["path"]: f["parent_id"] for f in peer.result_view(second)["files"]}
        self.assertEqual(actual, parents)

    def test_agy_reads_large_pinned_files_without_a_shell_or_inline_retry(self):
        # A glob in the storage parent must not widen the read rule or make
        # a legitimate attachment fall back to a prefix.
        self.hub.repo.runs = self.root / "sessions [test] (1)"
        binary = self.root / "agy"
        binary.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
from pathlib import Path
if "/model" in sys.argv:
    sys.exit()
args = json.loads(sys.argv[sys.argv.index("--settings")+1])
root = Path.cwd()
assert "sessions [test]" not in str(root)
Path(__file__).with_name("temporary").write_text(str(root))
assert args["permissions"]["allow"] == [f"read_file({root/'in'})", f"read_file({root/'manifest.json'})"]
assert "--mode" not in sys.argv and "--sandbox" in sys.argv
prompt = json.loads(input())["message"]["content"]
assert "TAIL-" not in prompt and "原项目只读，路径为" not in prompt
assert "不运行命令" in prompt
file = root / "in" / "资料 (1)" / "[large].py"
assert file.stat().st_size > 48000
print(json.dumps(dict(event="result",result=dict(status="SUCCESS",response=file.read_text()[-8:]))))
''')
        binary.chmod(0o700)
        self.hub.registry.register("agy", "agy", [str(binary)])
        name = "资料 (1)/[large].py"
        file = self.project / name
        file.parent.mkdir()
        file.write_text("x" * 75000 + "TAIL-123")
        turn = self.submit(files=[name], workspace=str(self.project), target="agy")
        file.write_text("已更新")
        result = self.work(turn)
        self.assertEqual(result["status"], "done", result["error"])
        self.assertEqual(result["messages"][-1]["body"], "TAIL-123")
        self.assertNotIn("input_notice", result["messages"][-1])
        self.assertFalse(Path((self.root / "temporary").read_text()).exists())
        self.assertEqual(file.read_text(), "已更新")

    def test_agy_permission_denial_retries_once_with_pinned_inline_files(self):
        cmd = self.root / "agy"
        cmd.write_text("#!" + sys.executable + "\n" + r'''
import json, sys
from pathlib import Path
if "/model" in sys.argv:
    print("{}")
    sys.exit()
assert "--sandbox" in sys.argv and "--dangerously-skip-permissions" not in sys.argv
prompt = json.loads(input())["message"]["content"]
with (Path(__file__).parent / "attempts").open("a") as log:
    print(json.dumps(prompt), file=log)
if "PINNED-SOURCE" not in prompt or "始终拒绝" in prompt:
    permission = "read_file" if "拒绝读文件" in prompt else "command"
    print(f'jetski: no output produced — a tool required the "{permission}" permission that headless mode cannot prompt for, so it was auto-denied.', file=sys.stderr)
    sys.exit(1)
assert not list(Path.cwd().iterdir())
assert "内置只读文件查看工具" not in prompt
assert "allow" not in json.loads(sys.argv[sys.argv.index("--settings")+1])["permissions"]
assert "不调用工具" in prompt
print(json.dumps(dict(event="result",result=dict(status="SUCCESS",response="已核对文本"))))
''')
        cmd.chmod(0o700)
        self.hub.registry.register("agy", "agy", [str(cmd)])
        inputs = [{"path": "orders.py", "content": "PINNED-SOURCE" + "x" * 51000 + "TRUNCATED-END"},
                  {"path": "readme.md", "content": "后面的短文件"}]
        result = self.work(self.submit(files=inputs, workspace=str(self.project), target="agy"))
        self.assertEqual(result["status"], "done", result["error"])
        self.assertEqual(result["messages"][-1]["body"], "已核对文本")
        self.assertEqual(result["messages"][-1]["input_file_ids"], [f["id"] for f in result["messages"][0]["files"]])
        log = self.root / "attempts"
        first, second = map(json.loads, log.read_text().splitlines())
        self.assertNotIn("PINNED-SOURCE", first)
        self.assertIn("PINNED-SOURCE", second)
        self.assertIn("后面的短文件", second)
        excerpts = [json.loads(line) for line in second.splitlines() if line.startswith('{"input":')]
        self.assertEqual(sum(len(item["text"]) for item in excerpts), 48000)
        self.assertIn('"partial": true', second)
        notice = {"mode": "text", "denied": "command", "partial": [
            {"path": "orders.py", "chars": 48000 - len(inputs[1]["content"]),
             "total_chars": len(inputs[0]["content"])}]}
        self.assertEqual(result["messages"][-1]["input_notice"], notice)
        self.assertEqual(peer.result_view(result)["input_notice"], notice)
        self.assertNotIn("TRUNCATED-END", second)
        self.assertNotIn(str(self.project), second)
        self.assertNotIn("完整文件请读取", second)
        rejected = self.work(self.submit(request_id="deny", target="agy", files=inputs, message="始终拒绝"))
        self.assertEqual(rejected["status"], "failed")
        self.assertEqual(len(log.read_text().splitlines()), 4)
        no_files = self.work(self.submit(request_id="none", target="agy", files=[]))
        self.assertEqual(no_files["status"], "failed")
        self.assertEqual(len(log.read_text().splitlines()), 5)
        read = self.work(self.submit(request_id="read", target="agy", files=inputs, message="拒绝读文件"))
        self.assertEqual(read["status"], "done", read["error"])
        self.assertEqual(read["messages"][-1]["body"], "已核对文本")
        self.assertEqual(read["messages"][-1]["input_notice"], {**notice, "denied": "read_file"})
        self.assertEqual(len(log.read_text().splitlines()), 7)

    def test_plain_command_cannot_replace_an_excerpt_via_stdout_or_out(self):
        source = "head=1\n" + "# filler\n" * 8000 + "tail=42\n"
        for disk in (False, True):
            with self.subTest(disk=disk):
                marker = self.root / str(disk)
                self.script("alpha", f"""
Path({str(marker)!r}).touch()
data = next(json.loads(s) for s in prompt.splitlines() if s.startswith('{{"input":'))
text = data['text'].replace('head=1', 'head=2')
if {disk}:
    Path('out/foo.py').write_text(text)
else:
    print('交付\\n[[PP:FILE]]\\n' + text + '\\n[[PP:END_FILE]]')
""")
                done = self.work(self.submit(request_id=str(disk), files=[{"path": "foo.py", "content": source}],
                                             steps=[step("alpha", "foo.py"), step("beta", "check.md")]))
                self.assertEqual((done["status"], done["step"]), ("failed", 0))
                self.assertIn("节选", done["error"])
                self.assertFalse(marker.exists())
                original, = self.hub.list_room_files(done["room_id"])["files"]
                self.assertEqual(self.contents(original), source)
                self.assertEqual(self.hub.room(done["room_id"])["input_file_ids"], [original["id"]])

    def test_plain_command_can_report_or_edit_a_complete_target_with_other_excerpts(self):
        self.script("alpha", 'print("已检查可见部分")')
        self.script("beta", """
assert '基于节选生成' in prompt
Path('out/a.py').write_text('y')
print('已改小文件')
""")
        turn = self.submit(files=[{"path": "a.py", "content": "x"}, {"path": "b.py", "content": "乙" * 48000}],
                           steps=[step("alpha", "review.md"), step("beta", "a.py")])
        done = self.work(turn)
        self.assertEqual(done["status"], "done", done["error"])
        report, edit = done["messages"][1:]
        self.assertEqual(report["input_notice"], {"mode": "text", "denied": "", "partial": [
            {"path": "b.py", "chars": 47999, "total_chars": 48000}]})
        self.assertTrue(report["files"][0]["based_on_excerpts"])
        self.assertEqual(self.contents(edit["files"][0]), "y")
        self.assertEqual(edit["input_notice"]["partial"][0]["path"], "b.py")
        self.assertEqual(len(peer.result_view(done)["input_notices"]), 2)

    def test_mixed_width_text_fits_and_can_be_edited_even_when_utf8_bytes_do_not(self):
        self.script("alpha", r"""
items = [json.loads(s) for s in prompt.splitlines() if s.startswith('{"input":')]
assert len(items) == 2 and not any(item['partial'] for item in items)
assert {i["input"]: i["text"] for i in items} == {"code.py": "x" * 30000, "zh.md": "文" * 11000}
print("[[PP:FILE]]\nmodified\n[[PP:END_FILE]]")
""")
        files = [{"path": "code.py", "content": "x" * 30000}, {"path": "zh.md", "content": "文" * 11000}]
        done = self.work(self.submit(files=files, steps=[step("alpha", "code.py")]))
        self.assertEqual(done["status"], "done", done["error"])
        edit = done["messages"][-1]
        self.assertNotIn("input_notice", edit)
        self.assertEqual(self.contents(edit["files"][0]), "modified\n")

    def test_mixed_width_excerpts_use_the_full_budget_after_short_files(self):
        self.script("alpha", r"""
items = [json.loads(s) for s in prompt.splitlines() if s.startswith('{"input":')]
assert {i['input']: i['text'] for i in items} == {
    'code.py': 'x' * 18500, 'zh.md': '文' * 11000, 'emoji.md': '🐧' * 18500}
print("已检查可见部分")
""")
        files = [{"path": "code.py", "content": "x" * 30000}, {"path": "zh.md", "content": "文" * 11000},
                 {"path": "emoji.md", "content": "🐧" * 20000}]
        done = self.work(self.submit(files=files, target="alpha"))
        self.assertEqual(done["status"], "done", done["error"])
        self.assertCountEqual(done["messages"][-1]["input_notice"]["partial"], [
            {"path": "code.py", "chars": 18500, "total_chars": 30000},
            {"path": "emoji.md", "chars": 18500, "total_chars": 20000}])

    def test_republishing_the_same_report_keeps_its_provenance_without_a_new_read_warning(self):
        self.script("alpha", "print('仅检查了开头')")
        first = self.work(self.submit(target="alpha", output="report.md",
                                      files=[{"path": "large.md", "content": "x" * 50001}]))
        room = first["room_id"]
        original, = first["messages"][-1]["files"]
        self.assertTrue(original["based_on_excerpts"])
        self.script("beta", "sys.stdout.buffer.write(Path('in/report.md').read_bytes())")
        copy = self.work(self.submit(request_id="copy", room_id=room, target="beta",
                                     files=[{"id": original["id"]}], output="report.md"))
        repost = copy["messages"][-1]
        second, = repost["files"]
        self.assertNotIn("input_notice", repost)
        self.assertEqual((second["sha256"], second["parent_id"]), (original["sha256"], original["id"]))
        self.close(self.hub)
        self.hub = self.open()
        for file in (second, peer.result_view(copy)["files"][-1], self.hub.list_room_files(room)["files"][0],
                     self.hub.room(room)["turns"][-1]["messages"][-1]["files"][0],
                     self.hub.read_room_file(room, second["id"])):
            self.assertIs(file.get("based_on_excerpts"), True)
        self.script("gamma", """
files = json.loads(Path('manifest.json').read_text())['files']
assert len(files) == 1 and files[0]['based_on_excerpts'] is True
assert '基于节选生成' in prompt
print('知悉限制')
""")
        verify = self.work(self.submit(request_id="verify", room_id=room, target="gamma",
                                       files=[{"id": second["id"]}]))
        self.assertEqual(verify["status"], "done", verify["error"])

    def install_file_plugin(self, script):
        class Plugin(Adapter):
            id = name = binary = "fixture"
            capabilities = Capabilities(file_input=True, file_output=True)

            def prepare(self, command, prompt, workspace, progress):
                return list(command), AgyReply(prompt, progress)

        binary = self.root / "fixture"
        binary.write_text("#!" + sys.executable + "\nimport sys, json\nfrom pathlib import Path\n" + script)
        binary.chmod(0o700)
        plugins = patch.dict(ADAPTERS, {"fixture": Plugin()})
        plugins.start()
        self.addCleanup(plugins.stop)
        self.hub.registry.register("fixture", "fixture", [str(binary)])

    def test_only_successful_protocol_completion_can_publish_disk_output(self):
        self.install_file_plugin(r'''
prompt = sys.stdin.read()
Path("out/answer.py").write_text("value=42\n")
if "缺少终态" in prompt:
    print(json.dumps({"event":"init","init":{}}))
elif "执行失败" in prompt:
    print(json.dumps({"event":"result","result":{"status":"FAILED","error":"failed to complete"}}))
else:
    print("non-fatal diagnostic", file=sys.stderr)
    print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":""}}))
''')
        for case in ("执行失败", "缺少终态", "正常交付"):
            with self.subTest(case=case):
                turn = self.work(self.submit(request_id=case, message=case, target="fixture", output="answer.py"))
                published = self.hub.list_room_files(turn["room_id"])["files"]
                if case == "正常交付":
                    self.assertEqual(turn["status"], "done", turn["error"])
                    self.assertEqual(self.contents(published[0]), "value=42\n")
                else:
                    self.assertEqual((turn["status"], turn["step"]), ("failed", 0))
                    self.assertFalse(published)

    def test_only_the_successful_text_retry_can_deliver_a_file(self):
        self.install_file_plugin(r'''
prompt = sys.stdin.read()
marker = Path(__file__).with_suffix(".dir")
if Path("manifest.json").exists():
    assert "写入 out/module.py" in prompt
    marker.write_text(str(Path.cwd()))
    Path("out/module.py").write_text("stale=2\n")
    result = {"status":"FAILED","error":{"code":"HEADLESS_PERMISSION_DENIED","permission":"read_file"}}
else:
    assert not Path(marker.read_text()).exists() and not list(Path.cwd().iterdir())
    assert "original=1" in prompt and "写入 out/" not in prompt
    result = {"status":"SUCCESS","response":"正确新稿\n[[PP:FILE]]\nfixed=3\n[[PP:END_FILE]]"
              if "完整重试" in prompt else "缺少交付物"}
print(json.dumps({"event":"result","result":result}))
''')
        self.script("beta", "print(Path('in/module.py').read_text())")
        args = dict(files=[{"path": "module.py", "content": "original=1\n"}],
                    steps=[step("fixture", "module.py"), step("beta", "receipt.md")])
        done = self.work(self.submit(message="完整重试", **args))
        self.assertEqual(done["status"], "done", done["error"])
        original, editor, reader = done["messages"]
        published, = editor["files"]
        self.assertEqual(editor["body"], "正确新稿")
        self.assertEqual(editor["input_notice"]["denied"], "read_file")
        self.assertEqual(published["parent_id"], original["files"][0]["id"])
        self.assertEqual(self.contents(published), "fixed=3\n")
        self.assertEqual(reader["body"], "fixed=3")
        failed = self.work(self.submit(request_id="missing", **args))
        self.assertEqual((failed["status"], failed["step"]), ("failed", 0))
        self.assertIn("未交付", failed["error"])
        only, = self.hub.list_room_files(failed["room_id"])["files"]
        self.assertEqual(self.contents(only), "original=1\n")

    def test_text_retry_distinguishes_the_original_denial_from_a_new_one(self):
        self.install_file_plugin(r'''
prompt = sys.stdin.read()
if Path("manifest.json").exists():
    result = {"status":"FAILED","error":{"code":"HEADLESS_PERMISSION_DENIED","permission":"read_file"}}
else:
    assert "完整原文" in prompt
    result = {"status":"SUCCESS","response":"交付\n[[PP:FILE]]\n修改后\n[[PP:END_FILE]]"}
    if "再次拒绝" in prompt:
        result["error"] = {"code":"PERMISSION_DENIED","permission":"command"}
print(json.dumps({"event":"result","result":result}))
''')
        self.script("beta", "print(Path('in/original.md').read_text())")
        for case in ("再次拒绝", "成功重试"):
            with self.subTest(case=case):
                done = self.work(self.submit(request_id=case, message=case,
                    files=[{"path": "original.md", "content": "完整原文"}],
                    steps=[step("fixture", "original.md"), step("beta", "readback.md")]))
                if case == "再次拒绝":
                    self.assertEqual((done["status"], done["step"]), ("failed", 0))
                    self.assertIn("未发布", done["error"])
                    original, = self.hub.list_room_files(done["room_id"])["files"]
                    self.assertEqual(self.contents(original), "完整原文")
                else:
                    self.assertEqual(done["status"], "done", done["error"])
                    self.assertEqual(done["messages"][1]["input_notice"],
                                     {"mode": "text", "denied": "read_file", "partial": []})
                    self.assertEqual(done["messages"][2]["body"], "修改后")

    def test_denied_edit_cannot_replace_a_truncated_input_or_start_the_next_step(self):
        # Real CLI protocol, isolated executable. If a text retry is ever
        # launched it will return a valid but dangerously short replacement.
        binary = self.root / "agy"
        binary.write_text("#!" + sys.executable + "\n" + r'''
import sys, json
from pathlib import Path
if "/model" in sys.argv:
    sys.exit()
base = Path(__file__).parent
prompt = json.loads(input())["message"]["content"]
full = Path("in/foo.py")
with (base/"calls").open("a") as log:
    print("file" if full.exists() else "text", file=log)
if full.exists() and not (base/"restored").exists():
    print('jetski: no output produced — a tool required the "read_file" permission that headless mode cannot prompt for, so it was auto-denied.', file=sys.stderr)
    sys.exit(1)
content = full.read_text().replace("head = 1", "head = 2") if full.exists() else "head = 2\n"
print(json.dumps({"event":"result", "result":{"status":"SUCCESS",
    "response":"交付\n[[PP:FILE]]\n" + content + "[[PP:END_FILE]]"}}))
''')
        binary.chmod(0o700)
        self.hub.registry.register("agy", "agy", [str(binary)])
        self.script("beta", """
data = Path('in/foo.py').read_bytes()
assert data.startswith(b'head = 2') and data.endswith(b'tail = 1\\n')
print(len(data))
""")
        source = "head = 1\n#" + "s" * 75000 + "\ntail = 1\n"
        result = self.work(self.submit(files=[{"path": "foo.py", "content": source}],
                                       steps=[step("agy", "foo.py"), step("beta", "check.md")]))
        self.assertEqual((result["status"], result["step"]), ("failed", 0))
        self.assertIn("节选", result["error"])
        self.assertEqual((self.root / "calls").read_text(), "file\n")
        original, = self.hub.list_room_files(result["room_id"])["files"]
        self.assertEqual(self.contents(original), source)
        self.assertEqual(self.hub.room(result["room_id"])["input_file_ids"], [original["id"]])
        (self.root / "restored").touch()
        done = self.work(self.hub.change_turn(result["id"], "retry"))
        self.assertEqual((done["status"], done["step"]), ("done", 2), done["error"])
        self.assertEqual(done["messages"][-1]["body"], "75020")
        self.assertEqual(done["messages"][1]["files"][0]["parent_id"], original["id"])
        self.assertNotIn("input_notice", done["messages"][1])

    def restricted_agent(self, nameless=False):
        binary = self.root / "agy"
        binary.write_text("#!" + sys.executable + "\n" + f"nameless = {nameless}\n" + r'''
import sys, json
if "/model" in sys.argv:
    sys.exit()
input()
if nameless:
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool",
                      "tool_info": {"error": {"code": "PERMISSION_DENIED"}}}}))
else:
    print('jetski: no output produced — a tool required the "read_file" permission that headless mode cannot prompt for, so it was auto-denied.', file=sys.stderr)
print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"仅部分可读"}}))
''')
        binary.chmod(0o700)
        self.hub.registry.register("agy", "agy", [str(binary)])
        return {"target": "agy", "files": [{"path": "a.md", "content": "原文"}]}

    def test_nonempty_restricted_reply_is_not_published_as_a_report_or_revision(self):
        args = self.restricted_agent()
        reply = self.work(self.submit(**args))
        receipt = peer.result_view(reply)
        self.assertEqual(receipt["reply"], "仅部分可读")
        self.assertEqual(receipt["input_notice"], {"mode": "files", "denied": "read_file", "partial": []})
        for output in ("report.md", "a.md"):
            failed = self.work(self.submit(request_id=output, output=output, **args))
            self.assertEqual((failed["status"], failed["step"]), ("failed", 0))
            self.assertIn("未发布", failed["error"])
            self.assertEqual(len(peer.result_view(failed)["files"]), 1)

    def test_nameless_tool_denial_does_not_publish_a_successful_but_incomplete_answer(self):
        args = self.restricted_agent(nameless=True)
        opinion = self.work(self.submit(**args))
        self.assertEqual(opinion["messages"][-1]["input_notice"]["denied"], "tool")
        failed = self.work(self.submit(request_id="replace", output="a.md", **args))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("未发布", failed["error"])
        only, = peer.result_view(failed)["files"]
        self.assertEqual(self.contents(only), "原文")

    def test_agy_text_fallback_respects_stop_and_remaining_deadline(self):
        binary = self.root / "agy"
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o700)
        self.hub.registry.register("agy", "agy", [str(binary)])
        for case in ("expired", "cancelled", "remaining"):
            budgets = []
            def attempt(inv, actor, prompt, cwd, *, text_only=False):
                budgets.append(inv.timeout)
                self.assertEqual(text_only, len(budgets) == 2)
                if len(budgets) == 1:
                    if case == "cancelled":
                        inv.cancel()
                    raise HeadlessPermissionDenied("没有授权")
                return "完成"

            turn = self.submit(request_id=case, target="agy", files=[{"path": "x", "content": "示例"}])
            with self.subTest(case=case), patch("handoff.time") as clock, patch.object(rooms.Invocation, "run", attempt):
                clock.monotonic.side_effect = [0, 10000 if case == "expired" else 10]
                result = self.work(turn)
                if case == "remaining":
                    self.assertEqual(result["status"], "done", result["error"])
                    self.assertEqual(budgets, [budgets[0], budgets[0] - 10])
                else:
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(len(budgets), 1)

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

    def test_discussion_text_alone_cannot_change_an_existing_text_file(self):
        for name in ("notes.md", "README.TXT"):
            with self.subTest(path=name):
                self.script("alpha", "print('无法处理这份材料。')")
                self.script("beta", f"print(Path('in/{name}').read_text())")
                failed = self.work(self.submit(request_id=name, files=[{"path": name, "content": "正文"}],
                                               steps=[step("alpha", name), step("beta", "review.md")]))
                self.assertEqual((failed["status"], failed["step"]), ("failed", 0))
                self.assertIn("原版", failed["error"])
                original, = self.hub.list_room_files(failed["room_id"])["files"]
                self.assertEqual(self.contents(original), "正文")
                self.script("alpha", r"""
assert "同名" in prompt and "直接返回完整报告正文" not in prompt
print("已修改\n[[PP:FILE]]\n新版\n[[PP:END_FILE]]")
""")
                done = self.work(self.hub.change_turn(failed["id"], "retry"))
                self.assertEqual(done["status"], "done", done["error"])
                self.assertEqual(done["messages"][-1]["body"], "新版")
                self.assertEqual(self.contents(done["messages"][1]["files"][0]), "新版\n")

    def test_unmarked_copy_compares_exact_stdout_and_keeps_chat_text_separate(self):
        self.script("alpha", "sys.stdout.buffer.write(Path('in/report.md').read_bytes())")
        self.script("beta", "sys.stdout.buffer.write(Path('in/report.md').read_bytes())")
        for index, content in enumerate(("note", "note\n", "line\r\n", "    首行  \r\n\t第二行\t \n\n")):
            with self.subTest(content=content):
                result = self.work(self.submit(request_id=str(index), files=[{"path": "report.md", "content": content}],
                                               steps=[step("alpha", "report.md"), step("beta", "report.md")]))
                self.assertEqual(result["status"], "done", result["error"])
                versions = [m["files"][0] for m in result["messages"]]
                self.assertEqual([self.contents(f) for f in versions], [content] * 3)
                for prev, current in zip(versions, versions[1:]):
                    self.assertEqual(current["parent_id"], prev["id"])
                self.assertEqual([m["body"] for m in result["messages"][1:]], [content.strip()] * 2)

    def test_unmarked_copy_cannot_hide_changes_by_normalizing_output(self):
        changes = [("same", b"same\n"), ("same", b"    same"), ("same\n", b"same\r\n"), ("\ufffd", b"\xff")]
        for index, (source, raw) in enumerate(changes):
            with self.subTest(source=source, raw=raw):
                self.script("alpha", f"sys.stdout.buffer.write({raw!r})")
                result = self.work(self.submit(request_id=str(index), files=[{"path": "a.txt", "content": source}],
                                               steps=[step("alpha", "a.txt"), step("beta", "report.md")]))
                self.assertEqual((result["status"], result["step"]), ("failed", 0))
                original, = self.hub.list_room_files(result["room_id"])["files"]
                self.assertEqual(self.contents(original), source)

    def test_new_stdout_report_preserves_indentation_and_only_removes_one_line_ending(self):
        reports = [("    x = 1\n    y = 2  ", "\n"), ("\t首行\r\n下一行\r\n", "\r\n"), ("    结尾  ", "")]
        for index, (content, ending) in enumerate(reports):
            with self.subTest(content=content):
                self.script("alpha", f"sys.stdout.buffer.write({(content + ending).encode()!r})")
                result = self.work(self.submit(request_id=str(index), target="alpha", output="report.md"))
                self.assertEqual(result["status"], "done", result["error"])
                reply = result["messages"][-1]
                self.assertEqual(self.contents(reply["files"][0]), content)
                self.assertEqual(reply["body"], content.strip())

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

    def test_whitespace_only_output_is_never_a_delivery(self):
        for i, script in enumerate((
                r"print(' \u3000\t')",
                r"print('[[PP:FILE]]\n\u3000\n[[PP:END_FILE]]')",
                r"Path('out/report.md').write_text('\u3000')",
                "Path('out/report.md').write_text('draft')\nprint('\u3000[[PP:PASS]]')")):
            with self.subTest(script=script):
                self.script("alpha", script)
                result = self.work(self.submit(request_id=str(i), target="alpha", output="report.md"))
                self.assertEqual((result["status"], result["step"]), ("failed", 0))
                self.assertFalse(self.hub.list_room_files(result["room_id"])["files"])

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
        self.assertEqual(split_delivery(report, "review.md", report_from_stdout=True), (report, report))
        for bad in ("[[PP:PASS]]", "[[PP:FILE]]\n不完整", answer + "\n其他", answer + "\n" + answer):
            with self.assertRaises(RuntimeError):
                split_delivery(bad, "review.md", report_from_stdout=True)

    def test_a_disk_artifact_does_not_override_an_explicit_pass_or_conflicting_envelope(self):
        for i, answer in enumerate(("[[PP:PASS]]", "交付\n[[PP:FILE]]\nother\n[[PP:END_FILE]]",
                                    "交付\n[[PP:FILE]]\nsame\n[[PP:END_FILE]]")):
            self.script("alpha", f"Path('out/review.md').write_text('same\\n')\nprint({answer!r})")
            done = self.work(self.submit(request_id=str(i), target="alpha", output="review.md"))
            with self.subTest(answer=answer):
                files = self.hub.list_room_files(done["room_id"])["files"]
                if i == 2:
                    self.assertEqual(done["status"], "done", done["error"])
                    self.assertEqual(done["messages"][-1]["body"], "交付")
                    self.assertEqual(self.contents(files[0]), "same\n")
                else:
                    self.assertEqual(done["status"], "failed")
                    self.assertFalse(files)

    def test_delivery_examples_in_a_report_are_not_an_extra_file(self):
        example = "报告\r\n~~~~text\r\n[[PP:FILE]]\r\n示例\r\n[[PP:END_FILE]]\r\n~~~~\r\n结论"
        self.assertEqual(split_delivery(example, "report.md", report_from_stdout=True), (example, example))
        wrapped = "已修改\n[[PP:FILE]]\n" + example + "\n[[PP:END_FILE]]\n  "
        self.assertEqual(split_delivery(wrapped, "report.md"), ("已修改", example + "\n"))

    def test_unclosed_fences_in_a_payload_do_not_hide_its_end_or_duplicates(self):
        prefix = "已完成\r\n[[PP:FILE]]\r\n"
        suffix = "[[PP:END_FILE]]\r\n"
        example = "~~~text\n[[PP:FILE]]\n示例\n[[PP:END_FILE]]\n~~~\n"
        for body in ("~~~\nplain\n", "```python\r\n    pass\r\n", example + "~~~\n"):
            with self.subTest(body=body):
                self.assertEqual(split_delivery(prefix + body + suffix, "file.txt"), ("已完成", body))
                for bad in (prefix + body, prefix + body + suffix + "附言", prefix + body + suffix + prefix + suffix):
                    with self.assertRaises(RuntimeError):
                        split_delivery(bad, "file.txt", report_from_stdout=True)

    def test_unclosed_example_before_a_delivery_never_becomes_a_file(self):
        example = "示例\n~~~text\n[[PP:FILE]]\n示例\n[[PP:END_FILE]]"
        self.assertEqual(split_delivery(example, "report.md", report_from_stdout=True), (example, example))
        with self.assertRaises(RuntimeError):
            split_delivery(example, "module.py")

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

    def test_conflicting_web_share_during_delivery_does_not_poison_followup(self):
        first = self.submit(target="alpha", output="Report.md")
        room = first["room_id"]
        def publish(inv, actor, prompt, cwd):
            with self.assertRaises(rooms.Problem) as conflict:
                self.hub.submit({"room_id": room, "request_id": "share", "note": True, "message": "分享",
                                 "add_files": [{"path": "report.md", "content": "另一个文件"}]}, web=True)
            self.assertEqual(conflict.exception.code, "file_conflict")
            return "已交付"

        with patch.object(rooms.Invocation, "run", publish):
            done = self.work(first)
        self.assertEqual(done["status"], "done", done["error"])
        next_turn = self.work(self.submit(target="beta", request_id="more", room_id=room))
        self.assertEqual(next_turn["status"], "done", next_turn["error"])
        self.assertEqual(next_turn["messages"][1]["input_file_ids"], [done["messages"][1]["files"][0]["id"]])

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
        turn = self.submit(steps=[step("alpha", "out.md")], files=[{"path": "long.md", "content": "x" * 48001}])
        publish = self.hub.repo.files.attach
        tries = []
        def busy(room, message, files, *, input_notice):
            publish(room, message, files, input_notice=input_notice)
            tries.append(files[0].digest)
            if len(tries) == 1:
                raise sqlite3.OperationalError("database is locked")
        with patch.object(self.hub.repo.files, "attach", busy), patch.object(rooms.Invocation, "run", return_value="answer") as run:
            result = self.work(turn)
        self.assertEqual(result["status"], "done")
        run.assert_called_once()
        self.assertEqual(len(tries), 2)
        self.assertEqual(len(result["messages"]), 2)
        report, source = self.hub.list_room_files(turn["room_id"])["files"]
        self.assertTrue(report["based_on_excerpts"])
        self.assertNotIn("based_on_excerpts", source)


if __name__ == "__main__":
    unittest.main()
