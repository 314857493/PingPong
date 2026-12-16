"""Antigravity headless messages and optional local model selection."""

import json
import subprocess

from cli_output import JsonReply, model_name
from ._base import Adapter, Capabilities


def agy_selection(binary, workspace, env):
    # /model is a local status command. It does not send the discussion to a model.
    try:
        status = subprocess.run([binary, "-p", "/model", "--output-format", "json"],
                                cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True)
        command = json.loads(status.stdout)["command"]
        if command["name"] == "model":
            return model_name(command["data"]["id"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return ""


class AgyReply(JsonReply):
    step = None

    def handle(self, event):
        if event.get("event") == "init" and isinstance(event.get("init"), dict):
            self.initial_model = model_name(event["init"].get("model"))
        elif event.get("event") == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "agent_response":
                index = step.get("step_index")
                self.append(step.get("text_delta"), reset=index != self.step)
                self.step = index
        elif event.get("event") == "result" and isinstance(event.get("result"), dict):
            result = event["result"]
            if str(result.get("status")).upper() == "SUCCESS":
                self.answer = result.get("response")
                self.model = model_name(result.get("model"))
            else:
                self.error = result.get("error")


class Antigravity(Adapter):
    id = "agy"
    name = "agy"
    icon = "antigravity.svg"
    binary = "agy"
    capabilities = Capabilities(model_reporting=True, file_input=True)
    order = 10
    selection = staticmethod(agy_selection)

    def matches(self, key, command):
        return len(command) == 1 and super().matches(key, command)

    def prepare(self, command, prompt, workspace, progress):
        args = [*command, "--mode", "plan", "--sandbox", "--disable-slash-commands",
                "--input-format", "stream-json", "--output-format", "stream-json"]
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        return args, AgyReply(stdin, progress)


adapter = Antigravity()
