"""Extract current instructions from free-form invitations for all routing decisions.

The API keeps explicit background separate. This reader handles pasted material
in the web composer and older clients. It never changes the stored message.
"""

import re

from message_text import instruction_lines


# Quoted examples, including Markdown block quotes, cannot assign roles.
_QUOTED = re.compile(r'^[ \t]*>[^\n]*|「[^」\n]*」|『[^』\n]*』|“[^”\n]*”|"[^"\n]*"', re.M)
_SECTION = re.compile(
    r"^(?:#{1,6}\s*)?(?:背景(?:信息|材料|说明)?|上下文|前情(?:提要)?|历史(?:记录|消息|对话)?|"
    r"讨论记录|聊天记录|实测记录|引用|示例|background|context|history|example)\s*(?:[:：]|$)", re.I)
_PAST = r"(?:上(?:一)?[次轮回]|前一[次轮回]|此前|之前|先前|刚才|刚刚|昨天|(?:last|previous)\s+(?:round|turn|time)\b|previously\b)"
_SUBJECT = r"[@＠][a-z][a-z0-9_-]*(?:[ \t]+[a-z][a-z0-9_-]*)?\s*"
_HISTORY = re.compile(r"^(?P<subject>" + _SUBJECT + r")?(?:在|回顾(?:一下)?|说到)?" + _PAST, re.I)
_REFERENCE = re.compile(r"(?:参考|看看|怎么看|结合|阅读|核对|复核|回顾|检查|关于|对于|针对)(?:一下)?\s*" + _PAST, re.I)
_NUMBERED = re.compile(r"^#?\d+(?=\s|[.、:：])")
_CURRENT = re.compile(r"(?:本[次轮]|这(?:一)?[次轮]|现在|接下来|this (?:round|time)\b|\bnow\b)", re.I)
_SECOND_PERSON = re.compile(r"你怎么看|你觉得|麻烦你?|帮我")
_REQUEST = re.compile(
    r"^(?:[再还想烦]?请|麻烦|劳烦|(?:让|叫)\s*[@＠]|改[为成用回让由请]|换成|任务[：:]|问题[：:]|要求[：:]|please\b|"
    r"[@＠].{1,80}?(?:请|你怎么看|你觉得|来回答|来评审|看看|看一下|补充一下))", re.I)
_BOUNDARY = re.compile(r"([，,。！？!?；;]|\.(?=\s|$))")


def _classify(clause, end, scope, previous_history):
    """Return the scope and the part that can still address a speaker."""
    if scope and _CURRENT.match(clause):
        scope = ""
    if scope in ("section", "sentence"):
        return scope, ""
    # A heading at the end of a line starts a block. Inline labels apply
    # only to that sentence. Neither can be overridden by a quoted request.
    heading = _SECTION.match(clause)
    if heading:
        return ("section" if not end and heading.end() == len(clause) else "sentence"), ""
    history = _HISTORY.match(clause)
    question = end in ("?", "？") and clause.startswith(("@", "＠"))
    if history:
        # “@A 上轮发现了问题” describes A. “@A 上轮为什么失败？”
        # still addresses A, but any names in the old problem are references.
        if history["subject"] and (question or _SECOND_PERSON.search(clause)):
            return "", history["subject"]
        return "past", ""
    if previous_history and _NUMBERED.match(clause):
        return "past", ""
    if scope == "past" and not (question or _REQUEST.match(clause)):
        return scope, ""
    # “请 @A 参考上轮 @B 的意见” addresses A. Stop at the object
    # of the request, retaining any other instructions in the next clause.
    reference = _REFERENCE.search(clause)
    return "", clause[:reference.start()] if reference else clause


def routing_text(message):
    """Keep instructions, dropping history at clause, sentence or section scope."""
    result = []
    scope = ""
    previous_history = False
    for line in instruction_lines(message):
        if not line:
            scope = ""
            previous_history = False
            continue
        parts = _BOUNDARY.split(_QUOTED.sub(" ", line))
        for i in range(0, len(parts), 2):
            clause = parts[i].strip()
            end = parts[i + 1] if i + 1 < len(parts) else ""
            if clause:
                scope, active = _classify(clause, end, scope, previous_history)
                if active:
                    result.append(active + end)
                previous_history = bool(scope)
            if end not in ("，", ",") and scope != "section":
                scope = ""
        result.append("\n")
    return "".join(result).strip()
