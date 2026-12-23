"""Antigravity headless messages and optional local model selection."""

import json
import re
import tempfile
from pathlib import Path

from cli_output import JsonReply, model_name
from errors import HeadlessPermissionDenied, UnsupportedSessionSettings, denied_permission, permission_message
from ._base import Adapter, Capabilities


def _can_scope_permissions(*, preserve_project=False):
    # --settings can replace the whole permissions object. Only replace it
    # when every restriction is covered by our stricter session denials.
    # Never copy personal rules (paths, commands, etc.) to the command line.
    path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError):
        return False
    rules = data.get("permissions", {}) if isinstance(data, dict) else None
    if not isinstance(rules, dict) or rules.keys() - {"allow", "ask", "deny"}:
        return False
    if preserve_project and rules:
        return False  # A project discussion may depend on an existing read grant.
    for kind, entries in rules.items():
        if not isinstance(entries, list):
            return False
        for rule in entries:
            if not isinstance(rule, str):
                return False
            if kind != "allow" and not re.fullmatch(r"(command|write_file)\(.+\)", rule):
                return False
    return True


def _literal_root(root):
    return not any(c in "*?[]()\r\n" for c in str(root))


def _session_settings(file_workspace=None, *, preserve_project=False):
    # agy 1.6.3 ignores --mode plan when slash expansion is disabled.
    # Select the default review mode explicitly instead of inheriting auto.
    settings = {"agentMode": "", "allowNonWorkspaceAccess": False}
    if not _can_scope_permissions(preserve_project=preserve_project):
        return settings
    rules = {"deny": ["command(*)", "write_file(*)"]}
    if file_workspace is not None:
        root = Path(file_workspace).resolve()
        # Use only generated paths, never a user-controlled attachment name.
        # Leave unusual roots to the normal workspace policy.
        if _literal_root(root):
            rules["allow"] = [f"read_file({root / 'in'})", f"read_file({root / 'manifest.json'})"]
    settings["permissions"] = rules
    return settings


_UNKNOWN_SETTINGS = re.compile(
    r"^(?:error:\s*)?(?:flag provided but not defined:|(?:unknown|unrecognized) (?:option|flag):?)"
    r"""\s+['"]?-{1,2}settings['"]?(?:\s|$)""", re.I | re.M)


def agy_selection(binary, read):
    # /model is a local status command. It does not send the discussion to a model.
    status = read([binary, "-p", "/model", "--output-format", "json"], timeout=10)
    command = json.loads(status)["command"]
    return model_name(command["data"]["id"]) if command["name"] == "model" else ""


class AgyReply(JsonReply):
    step = None
    started = False
    allow_text_retry = True

    def __init__(self, stdin, progress):
        super().__init__(stdin, progress)
        self._completed_responses = set()

    def _observe_denial(self, error, tool="", *, tool_step=False):
        # Only inspect error metadata. Model text, tool arguments and file
        # contents can all quote the very diagnostic we are looking for.
        details = error if isinstance(error, dict) else {}
        codes = {str(details.get(key, "")).upper() for key in ("type", "code")}
        if isinstance(error, str):
            codes.add(error.strip().upper())
        explicit = codes.intersection({"PERMISSION_DENIED", "PERMISSION_REJECTED"})
        if explicit:
            # Structured policy denials override an auto-denied message,
            # including a diagnostic emitted separately on stderr.
            self.allow_text_retry = False
        message = details.get("message") if details else error
        permission = denied_permission(message) if isinstance(message, str) else ""
        if not permission:
            tool = details.get("permission") or details.get("tool_name") or tool
            if not explicit and not codes.intersection({"HEADLESS_PERMISSION_DENIED", "PERMISSION_AUTO_DENIED"}):
                return ""
            # A nameless denial in a tool event or alongside an answer still
            # limits the evidence. A failed provider request can also be a 403.
            if not isinstance(tool, str) or not tool:
                if not tool_step and not self.answer:
                    return ""
                tool = "tool"
            permission = {"view_file": "read_file", "read_file": "read_file",
                          "run_command": "command", "command": "command"}.get(tool.lower(), "tool")
        self.record_denial(permission)
        return permission

    def handle(self, event):
        self.started = True
        if event.get("event") == "init" and isinstance(event.get("init"), dict):
            self.initial_model = model_name(event["init"].get("model"))
        elif event.get("event") == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict):
                return
            index = step.get("step_index")
            state = step.get("state")
            valid_index = type(index) is int and index >= 0
            if step.get("step_type") == "agent_response":
                if valid_index:
                    if index in self._completed_responses:
                        return
                    if state == "DONE":
                        self._completed_responses.add(index)
                self.append(step.get("text_delta"), reset=index != self.step)
                self.step = index
            elif step.get("step_type") in ("tool", "tool_call"):
                info = step.get("tool_info")
                info = info if isinstance(info, dict) else {}
                name = info.get("name") or step.get("tool_name")
                if info.get("error"):
                    self._observe_denial(info["error"], name, tool_step=True)
                if not valid_index:
                    return
                # Parallel calls can complete out of order. A failed step
                # consumes its ID but cannot count as fresh progress.
                if info.get("error") or state in ("FAILED", "CANCELLED"):
                    self.tool_finished(str(index), False, standalone=True)
                elif state == "DONE":
                    self.tool_finished(str(index), True, standalone=True)
                elif state == "ACTIVE" or (state is None and isinstance(name, str) and name.strip()):
                    self.tool_started(str(index))
        elif event.get("event") == "result" and isinstance(event.get("result"), dict):
            result = event["result"]
            if str(result.get("status")).upper() == "SUCCESS":
                self.finish(result.get("response"), model=result.get("model"), diagnostic=result.get("error"))
            else:
                self.fail(result.get("error"))

    def result(self, stderr):
        if not self.started and _UNKNOWN_SETTINGS.search(stderr):
            raise UnsupportedSessionSettings("客户端不支持会话设置。")
        answer, model, error = super().result(stderr)
        # A failed tool step can precede a later, unrelated failure. Only the
        # terminal error, or stderr for a generic no-output result, can retry.
        permission = self._observe_denial(self.error)
        diagnostic = self._observe_denial(stderr)
        reason = self.error.get("message", "") if isinstance(self.error, dict) else self.error
        if not self.error or re.fullmatch(r"(?:jetski:\s*)?no output(?: produced)?\.?", str(reason).strip(), re.I):
            permission = permission or diagnostic
        if permission or (self.permission_denied and not error.strip()):
            error = permission_message(permission or self.permission_denied, restricted=not self.allow_text_retry)
        if self.allow_text_retry and not answer.strip() and permission in ("command", "read_file"):
            raise HeadlessPermissionDenied("agy 未能答复。" + error, permission=permission)
        return answer, model, error


class Antigravity(Adapter):
    id = "agy"
    name = "agy"
    icon = "antigravity.svg"
    binary = "agy"
    capabilities = Capabilities(model_reporting=True, file_input=True)
    file_workspace_only = True
    order = 10

    def start_selection(self, binary, query):
        query.start(agy_selection, binary, query.read)

    def matches(self, key, command):
        return len(command) == 1 and super().matches(key, command)

    def handoff_base(self, base):
        # A literal parent lets us name precisely this job's files. Never
        # relocate to evade a personal read restriction.
        if not _literal_root(Path(base).resolve()) and _can_scope_permissions():
            alternate = Path(tempfile.gettempdir()).resolve()
            if _literal_root(alternate):
                return alternate
        return base

    def prepare(self, command, prompt, workspace, progress):
        prompt = ("需要查阅项目时仅使用内置只读文件工具，不运行命令。"
                  "仅依据所给文本作答时不调用工具。\n" + prompt)
        return self._request(command, prompt, progress, _session_settings(preserve_project=True))

    def prepare_files(self, command, prompt, workspace, progress):
        prompt = ("请用内置只读文件查看工具直接查阅 in/ 下的附件，长文件按需分段读取。"
                  "不运行命令，不调用 MCP，不查阅原项目。需要交付时按约定返回文本。无法读取时写明缺少的依据。\n"
                  + prompt)
        return self._request(command, prompt, progress, _session_settings(workspace))

    def prepare_text(self, command, prompt, workspace, progress):
        return self._request(command, prompt, progress, _session_settings())

    def prepare_legacy(self, command, prompt, workspace, progress):
        return self._request(command, "不运行命令，不修改文件。\n" + prompt, progress, None)

    @staticmethod
    def _request(command, prompt, progress, settings):
        mode = ["--settings", json.dumps(settings, ensure_ascii=False)] if settings else ["--mode", "plan"]
        args = [*command, *mode, "--sandbox", "--disable-slash-commands",
                "--input-format", "stream-json", "--output-format", "stream-json"]
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        reply = AgyReply(stdin, progress)
        reply.allow_text_retry = "permissions" in settings if settings is not None else _can_scope_permissions()
        return args, reply


adapter = Antigravity()
