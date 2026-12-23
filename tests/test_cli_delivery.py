"""Drive real room persistence through isolated command protocol fixtures."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rooms
from adapters import ADAPTERS


# Return a valid, nonempty final response despite a read denial, as a CLI
# would when the model explains why it could not finish the requested edit.
REVIEWER = r'''
import json, sys
from pathlib import Path
def emit(**event):
    print(json.dumps(event), flush=True)

if "/model" in sys.argv:
    emit(command={"name":"model","data":{"id":"fixture"}})
    sys.exit()
actor = json.loads(Path("manifest.json").read_text())["agent"]
denied = not (Path(__file__).parent / "allow").exists()
answer = "未能查阅原稿。" if denied else "修改完成\n[[PP:FILE]]\n正常修改后的报告\n[[PP:END_FILE]]"
if (Path(__file__).parent / "no_artifact").exists():
    answer = "未能查阅原稿。"
if actor == "codex":
    assert json.loads(input())["method"] == "initialize"
    emit(id=1, result={})
    assert json.loads(input())["method"] == "initialized"
    assert json.loads(input())["params"]["approvalPolicy"] == "never"
    emit(id=2, result={"thread":{"id":"t"}, "model":"fixture"})
    assert json.loads(input())["method"] == "turn/start"
    emit(id=3, result={"turn":{"id":"q"}})
    def item(stage, **fields):
        emit(method="item/"+stage, params={"threadId":"t", "turnId":"q", "item":fields})
    command = {"type":"commandExecution", "id":"read", "commandActions":[{"type":"read"}]}
    item("started", **command, status="inProgress")
    item("completed", **command, status="declined" if denied else "completed")
    item("completed", type="agentMessage", id="final", phase="final_answer", text=answer)
    emit(method="turn/completed", params={"threadId":"t", "turn":{"id":"q", "status":"completed"}})
elif actor in ("cc", "cursor"):
    assert "notes.md" in sys.stdin.read()
    denial = {"tool_name":"Read", "tool_use_id":"read", "tool_input":{"file_path":"private-path"}}
    emit(type="result", subtype="success", is_error=False, result=answer,
         permission_denials=[denial] if denied else [])
elif actor == "agy":
    assert "notes.md" in json.loads(input())["message"]["content"]
    result = {"status":"SUCCESS", "response":answer}
    if denied:
        result["error"] = {"code":"PERMISSION_DENIED", "permission":"read_file"}
    emit(event="result", result=result)
elif actor == "dsh":
    assert "notes.md" in sys.stdin.read()
    emit(type="session", sessionId="main")
    emit(type="tool_call", tool="read", callId="read")
    if denied:
        emit(type="tool_result", callId="read", status="error", error={"code":"FS_PERMISSION_DENIED"})
    else:
        emit(type="tool_result", callId="read", status="completed")
    emit(type="final", text=answer, model="fixture")
'''


class RestrictedDelivery(unittest.TestCase):
    clients = ("codex", "cc", "dsh", "cursor", "agy")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(rooms, "DATA", root))
        stack.enter_context(patch.object(rooms, "private_dir", lambda: root))
        stack.enter_context(patch.dict(os.environ, HOME=str(root), PATH=str(root), DSH_HOME=str(root)))
        self.hub = rooms.Rooms()
        self.hub.schedule = lambda room: None
        stack.callback(self.hub.db.close)
        stack.callback(self.hub.shutdown)
        for actor in self.clients:
            binary = root / ADAPTERS[actor].binary
            binary.write_text("#!" + sys.executable + "\n" + REVIEWER)
            binary.chmod(0o700)
            self.hub.registry.register(actor, actor, [str(binary)])
        reader = "from pathlib import Path\nprint(Path('in/notes.md').read_text())"
        self.hub.registry.register("reader", "reader", [sys.executable, "-B", "-c", reader])

    def run_turn(self, actor, output=None):
        request = {"target": actor} if not output else {"steps": [
            {"agent": actor, "task": "修改文档", "output": output},
            {"agent": "reader", "task": "核对结果", "output": "check.md"}]}
        turn = self.hub.submit({**request, "request_id": f"{actor}-{output}", "message": "评审并修改",
                                "files": [{"path": "notes.md", "content": "a" * 75000}]})
        self.hub.work(turn["room_id"])
        return self.hub.turn(turn["id"])

    def test_denial_limits_opinions_and_stops_revisions_and_reports_before_the_next_step(self):
        for actor in self.clients:
            with self.subTest(actor=actor, mode="opinion"):
                answer = self.run_turn(actor)["messages"][-1]
                self.assertEqual(answer["body"], "未能查阅原稿。")
                self.assertEqual(answer.get("input_notice"), {"mode": "files", "denied": "read_file", "partial": []})
                self.assertNotIn("private-path", json.dumps(answer))
            for name in ("notes.md", "report.md"):
                with self.subTest(actor=actor, output=name):
                    result = self.run_turn(actor, name)
                    self.assertEqual((result["status"], result["step"]), ("failed", 0))
                    self.assertIn("未发布", result["error"])
                    room = result["room_id"]
                    original, = self.hub.list_room_files(room)["files"]
                    self.assertEqual(self.hub.read_room_file(room, original["id"])["content"], "a" * 75000)
                    self.assertEqual(self.hub.room(room)["input_file_ids"], [original["id"]])

    def test_model_chat_without_permission_events_cannot_become_a_new_report_by_accident(self):
        (self.root / "allow").touch()
        (self.root / "no_artifact").touch()
        failed = {}
        for actor in self.clients:
            with self.subTest(actor=actor):
                result = self.run_turn(actor, "report.md")
                failed[actor] = result
                self.assertEqual((result["status"], result["step"]), ("failed", 0))
                self.assertIn("未交付", result["error"])
                self.assertEqual(len(self.hub.list_room_files(result["room_id"])["files"]), 1)
        (self.root / "no_artifact").unlink()
        for actor in self.clients:
            with self.subTest(actor=actor, retry=True):
                result = failed[actor]
                self.hub.change_turn(result["id"], "retry")
                self.hub.work(result["room_id"])
                done = self.hub.turn(result["id"])
                self.assertEqual(done["status"], "done", done["error"])
                self.assertEqual(done["messages"][1]["files"][0]["path"], "report.md")

    def test_authorized_markdown_revision_reaches_the_next_speaker(self):
        (self.root / "allow").touch()
        for actor in self.clients:
            with self.subTest(actor=actor):
                result = self.run_turn(actor, "notes.md")
                self.assertEqual((result["status"], result["step"]), ("done", 2), result["error"])
                _, edit, check = result["messages"]
                self.assertNotIn("input_notice", edit)
                self.assertEqual(edit["files"][0]["version"], 2)
                self.assertEqual(check["body"], "正常修改后的报告")
