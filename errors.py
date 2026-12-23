"""Errors that can be reported to local clients."""

import re


# The same diagnostic can arrive from a live CLI or from an older saved turn.
# Match only the provider's advice so a second speaker's failure stays intact.
_HEADLESS_DENIAL = re.compile(
    r'(?:jetski:\s*)?(?:no output produced\s*[-–—:]\s*)?'
    r"""a tool required the ["']([a-z_][\w.-]{0,63})["'] permission\s+"""
    r'that headless mode cannot prompt for,\s+so it was auto[- ]denied\b\.?'
    r'(?:\s+Add an allow-rule under permissions\.allow in settings\.json \(e\.g\. [^\r\n.]*\)\.)?'
    r'(?:\s+Alternatively, re-run with \S+ to auto-approve all tools\.)?', re.I)


def denied_permission(diagnostics):
    match = _HEADLESS_DENIAL.search(diagnostics.replace(r'\"', '"'))
    return match[1].lower() if match else ""


def permission_message(tool, *, restricted=False):
    action = {"command": "执行命令", "read_file": "读取文件"}.get(tool.lower(), "使用工具")
    if restricted:
        return f"{action}受限，请检查 agy 的权限设置。"
    return f"{action}需要授权，后台无法弹窗确认。"


def public_turn_error(error):
    """Translate saved diagnostics without changing stored data or message bodies."""
    return _HEADLESS_DENIAL.sub(lambda match: permission_message(match[1]), error) if error else error


class HeadlessPermissionDenied(RuntimeError):
    """The client could not request command or file-read approval and returned no answer."""

    def __init__(self, message, *, permission=""):
        super().__init__(message)
        self.permission = permission


class UnsupportedSessionSettings(RuntimeError):
    """The CLI rejected the settings flag before starting a conversation."""


class Problem(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or {400: "invalid_request", 403: "forbidden", 404: "not_found",
                             405: "method_not_allowed", 409: "conflict", 413: "invalid_size",
                             415: "unsupported_media_type"}.get(status, "internal_error")
