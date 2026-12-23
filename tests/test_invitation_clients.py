"""Check invitation boundaries without launching a server or an installed agent."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import api
import peer
from local import API, LEGACY_API, LocalError


ROOM = "a" * 16
MESSAGE = "请 @DSH 独立评审"
BACKGROUND = "  上轮 @Cursor 和 @agy 依次发言。\r\n最后总结。  "


@patch.dict(os.environ, TONGXI_RESPONDER="")
class InvitationClients(unittest.TestCase):
    def setUp(self):
        self.args = {"message": MESSAGE, "background": BACKGROUND, "participants": ["dsh", "cursor"]}
        self.turn = {"id": 1, "room_id": ROOM, "status": "done", "actors": ["dsh"], "messages": [
            {"actor": "codex", "body": MESSAGE, "background": BACKGROUND}, {"actor": "dsh", "body": "已看"}]}
        root = patch.object(peer, "ensure_server", return_value=API)
        request = patch.object(peer, "request")
        self.ensure = root.start()
        self.request = request.start()
        self.addCleanup(root.stop)
        self.addCleanup(request.stop)

    def test_background_is_optional_and_advertised_only_for_invitations(self):
        hello = peer.rpc("codex", {"id": 1, "method": "initialize"})["result"]
        tools = {t["name"]: t for t in peer.tool_list("codex")}
        ask = tools["ask_peer"]
        schema = ask["inputSchema"]
        self.assertEqual(schema["properties"]["background"]["type"], "string")
        self.assertNotIn("background", schema["required"])
        self.assertNotIn("background", tools["post_message"]["inputSchema"]["properties"])
        self.assertIn("background", hello["instructions"])
        self.assertIn("background", ask["description"])

    def test_mcp_retry_keeps_background_and_request_id_separate_from_the_question(self):
        self.request.side_effect = [ConnectionResetError(), self.turn]
        result = peer.rpc("codex", {"id": 1, "method": "tools/call",
                                    "params": {"name": "ask_peer", "arguments": self.args}})["result"]
        self.assertFalse(result["isError"])
        receipt = json.loads(result["content"][0]["text"])
        self.assertEqual(self.request.call_count, 2)
        for call in self.request.call_args_list:
            method, path, payload = call.args
            self.assertEqual((method, path), ("POST", API + "/turns"))
            self.assertEqual(payload["request_id"], receipt["request_id"])
            self.assertEqual((payload["message"], payload["background"]), (MESSAGE, BACKGROUND))

    def test_v1_whitelist_includes_background_for_both_turn_endpoints(self):
        service = Mock()
        service.submit.return_value = self.turn
        payload = {**self.args, "request_id": "abc"}
        for path, room in (("/turns", {}), (f"/rooms/{ROOM}/turns", {"room_id": ROOM})):
            api.dispatch(service, "POST", API + path, {}, payload, False, None)
            service.submit.assert_called_with({**payload, **room}, web=False)
        service.reset_mock()
        with self.assertRaisesRegex(api.Problem, "v1"):
            api.dispatch(service, "POST", LEGACY_API + "/turns", {}, payload, False, None)
        service.submit.assert_not_called()

    def test_lost_response_then_downgrade_preserves_original_key_without_a_legacy_write(self):
        self.ensure.side_effect = [API, LEGACY_API]
        self.request.side_effect = ConnectionResetError("lost reply")
        receipt = peer.use_tool("codex", "ask_peer", self.args)
        self.assertEqual(receipt["status"], "unconfirmed")
        self.request.assert_called_once()
        self.assertEqual(receipt["request_id"], self.request.call_args.args[2]["request_id"])

    def test_incompatible_requests_are_rejected_before_writing(self):
        for invalid in (None, ["旧讨论"], 1):
            with self.assertRaisesRegex(LocalError, "background"):
                peer.use_tool("codex", "ask_peer", {**self.args, "background": invalid})
        with self.assertRaisesRegex(LocalError, "background"):
            peer.use_tool("codex", "post_message", {**self.args, "room_id": ROOM})
        self.ensure.return_value = LEGACY_API
        with self.assertRaisesRegex(LocalError, "背景"):
            peer.use_tool("codex", "ask_peer", self.args)
        self.request.assert_not_called()
        self.request.return_value = self.turn
        peer.use_tool("codex", "ask_peer", {**self.args, "background": "\n   "})
        self.assertNotIn("background", self.request.call_args.args[2])

    def test_cli_ask_and_read_preserve_background_without_rerouting(self):
        def cli(*args):
            output = io.StringIO()
            with patch.object(sys, "argv", ["peer.py", "codex", *args]), redirect_stdout(output):
                peer.main()
            return json.loads(output.getvalue())

        agents = {"agents": [{"id": "codex"}]}
        page = {"messages": self.turn["messages"], "latest_turn": self.turn}
        self.request.side_effect = [agents, self.turn, agents, page]
        self.assertEqual(cli("ask", "--room", ROOM, "--background", BACKGROUND, MESSAGE)["reply"], "已看")
        method, path, payload = self.request.call_args.args
        self.assertEqual((method, path), ("POST", f"{API}/rooms/{ROOM}/turns"))
        self.assertEqual((payload["message"], payload["background"]), (MESSAGE, BACKGROUND))
        self.assertEqual(cli("read", "--room", ROOM)["messages"][0]["background"], BACKGROUND)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli("post", "--room", ROOM, "--background", BACKGROUND, MESSAGE)
        self.assertEqual(self.request.call_count, 4)
