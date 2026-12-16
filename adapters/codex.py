"""Codex App Server adapter."""

import json

from cli_output import JsonReply, model_name
from ._base import Adapter, Capabilities


class CodexReply(JsonReply):
    """One ephemeral read-only turn over the Codex app-server stdio protocol."""

    def __init__(self, prompt, workspace, progress):
        super().__init__("", progress)
        self.interactive = True
        self.prompt, self.workspace = prompt, str(workspace)
        self.thread_id = self.turn_id = self.message_id = None
        self.completed_text = ""
        self.send({"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "pingpong", "version": "1.0"}}})

    def send(self, request):
        self.outgoing.extend((json.dumps(request, ensure_ascii=False) + "\n").encode())

    def handle(self, event):
        if not self.interactive:
            return
        method, params = event.get("method"), event.get("params") or {}
        if "id" in event:
            if method:
                # Never grant permission or run a tool on behalf of the server.
                self.send({"id": event["id"], "error": {"code": -32601, "message": "Unsupported request"}})
            elif "error" in event:
                self.error = event["error"].get("message")
                self.interactive = False
            else:
                self.acknowledge(event["id"], event["result"])
            return
        if not self.thread_id or params.get("threadId") != self.thread_id:
            return
        if params.get("turnId", self.turn_id) != self.turn_id:
            return
        if method in ("item/started", "item/completed"):
            item = params["item"]
            if item["type"] != "agentMessage" or item.get("phase") == "commentary":
                return
            if method == "item/started":
                self.message_id = item["id"]
                self.draft = ""
            else:
                self.completed_text = item.get("text", "")
        elif method == "item/agentMessage/delta" and self.message_id and params["itemId"] == self.message_id:
            self.append(params["delta"])
        elif method == "turn/completed" and params["turn"]["id"] == self.turn_id:
            turn = params["turn"]
            if turn["status"] == "completed":
                self.answer = self.completed_text
            else:
                self.error = (turn.get("error") or {}).get("message") or turn["status"]
            self.interactive = False

    def acknowledge(self, request_id, result):
        if request_id == 1:
            self.send({"method": "initialized", "params": {}})
            self.send({"id": 2, "method": "thread/start", "params": {
                "cwd": self.workspace, "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never"}})
        elif request_id == 2:
            self.thread_id = result["thread"]["id"]
            self.model = model_name(result.get("model"))
            self.send({"id": 3, "method": "turn/start", "params": {
                "threadId": self.thread_id, "input": [{"type": "text", "text": self.prompt}]}})
        elif request_id == 3:
            self.turn_id = result["turn"]["id"]


class Codex(Adapter):
    id = "codex"
    name = "Codex"
    icon = "codex.png"
    binary = "codex"
    capabilities = Capabilities(model_reporting=True, file_input=True)
    order = 20

    def matches(self, key, command):
        return len(command) == 1 and super().matches(key, command)

    def prepare(self, command, prompt, workspace, progress):
        args = [*command, "app-server", "--stdio", "-c", 'sandbox_mode="read-only"',
                "-c", 'approval_policy="never"', "-c", 'mcp_servers.local_discussion={command="false",enabled=false}']
        return args, CodexReply(prompt, workspace, progress)


adapter = Codex()
