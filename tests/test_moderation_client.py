"""Exercise the MCP and CLI turn contract without launching an agent or a service."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peer


@patch.dict(os.environ, TONGXI_RESPONDER="")
class ModerationClient(unittest.TestCase):
    def setUp(self):
        self.turn = {"id": 7, "room_id": "a" * 16, "actors": ["agy", "codex", "agy"],
                     "participants": ["agy", "codex"], "step": 2, "status": "running",
                     "speakers": ["agy"], "messages": [{"actor": "codex", "body": "请讨论并给出结论"}]}

    def test_mcp_guidance_and_single_opinion_finish_in_one_turn(self):
        hello = peer.rpc("codex", {"id": 1, "method": "initialize"})["result"]
        ask = next(t for t in peer.tool_list("codex") if t["name"] == "ask_peer")
        for guidance in (hello["instructions"], ask["description"]):
            for key in ("target", "participants", "codex", "message", "wait_for_reply"):
                self.assertIn(key, guidance)
            self.assertNotIn("post_message", guidance)
        done = dict(self.turn, actors=["agy"], participants=["agy"], status="done", step=1,
                    messages=[{"actor": "codex", "body": "评审"}, {"actor": "agy", "body": "可行"}])
        result = peer.result_view(done)
        self.assertEqual(result["reply"], "可行")
        self.assertNotIn("next", result)

    def test_wait_reports_phase_and_stage_for_the_same_turn(self):
        for stage, status in (("moderate", "running"), ("verify", "queued"), ("close", "running")):
            with self.subTest(stage=stage), patch.object(peer, "ensure_server", return_value="/api/v1"), \
                    patch.object(peer, "request", return_value=dict(self.turn, status=status, stage=stage)) as request:
                receipt = peer.use_tool("codex", "wait_for_reply", {"turn_id": 7})
                request.assert_called_once_with("GET", "/api/v1/turns/7?wait=22", watch=None)
                self.assertEqual((receipt["status"], receipt["phase"], receipt["stage"]), ("pending", status, stage))
                self.assertEqual((receipt["turn_id"], receipt["speaker"], receipt["step"]), (7, "agy", 3))
                self.assertIn("wait_for_reply", receipt["next"])

    def test_partial_failure_keeps_the_active_speaker_and_wait_instructions(self):
        for status in ("running", "queued"):
            result = peer.result_view(dict(self.turn, status=status, speakers=["codex"], error="agy 未能答复。"))
            self.assertEqual(result["status"], "pending")
            self.assertEqual(result["detail"], "agy 未能答复。")
            self.assertEqual(result["speaker"], "codex")
            self.assertIn("wait_for_reply", result["next"])

    def test_legacy_turn_has_no_stage_and_uses_its_scheduled_speaker(self):
        del self.turn["speakers"]
        receipt = peer.result_view(self.turn)
        self.assertNotIn("stage", receipt)
        self.assertEqual(receipt["speakers"], ["agy"])

    def test_cli_prints_each_stage_change_once_and_keeps_stdout_json(self):
        output, progress = io.StringIO(), io.StringIO()
        responses = [{"agents": [{"id": "codex"}]}]
        responses += [dict(self.turn, stage=s) for s in ("moderate", "moderate", "verify", "close")]
        responses.append(dict(self.turn, status="done", step=3, speakers=[], summary=True,
                              messages=[*self.turn["messages"], {"actor": "agy", "body": "结论"}]))
        with patch.object(sys, "argv", ["peer.py", "codex", "wait", "--turn", "7"]), \
                patch.object(peer, "ensure_server", return_value="/api/v1"), \
                patch.object(peer, "request", side_effect=responses) as request, \
                redirect_stdout(output), redirect_stderr(progress):
            peer.main()
        self.assertTrue(all(call.args[0] == "GET" for call in request.call_args_list))
        result = json.loads(output.getvalue())
        self.assertTrue(result["summary"])
        self.assertEqual(result["reply"], "结论")
        self.assertNotIn("next", result)
        self.assertEqual(progress.getvalue().splitlines()[1:], ["agy · 梳理意见", "agy · 核实分歧", "agy · 整理结论"])
