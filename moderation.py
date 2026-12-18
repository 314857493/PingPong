"""Parse private discussion signals and bind a verification to the current turn."""

import json
import re


CONTROL_LINE = re.compile(r"^[ \t]*\[\[PP:", re.I | re.MULTILINE)
QUESTION_LIMIT = 500
IMPACT_LIMIT = 300
_INTENT = {"decision", "independent", "crosscheck"}
_VERIFICATION = {"target", "question", "message_ids", "file_ids", "impact"}


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate field")
    return values


def split_signal(answer):
    """Only one standalone control line may follow the visible reply."""
    marker = CONTROL_LINE.search(answer)
    if not marker:
        return answer, "", {}
    # Reserve the entire suffix even if a malformed or truncated control message
    # spans several lines. JSON arrays and quoted strings may themselves contain ]].
    body = answer[:marker.start()].rstrip()
    invalid = body, "invalid", {}
    tail = answer[marker.end():].rstrip()
    if not tail.endswith("]]") or "\n" in tail or "\r" in tail:
        return invalid
    parts = tail[:-2].split(None, 1)
    if not parts:
        return invalid
    directive = parts[0].lower()
    if directive in ("pass", "end") and len(parts) == 1:
        return body, directive, {}
    if len(parts) != 2:
        return invalid
    argument = parts[1].strip()
    if directive == "ask" and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", argument.lower()):
        return body, directive, {"target": argument.lower()}
    if directive not in ("intent", "verify"):
        return invalid
    try:
        payload = json.loads(argument, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return invalid
    if not isinstance(payload, dict):
        return invalid
    if directive == "intent":
        if ("decision" not in payload or payload.keys() - _INTENT
                or not all(isinstance(value, bool) for value in payload.values())):
            return invalid
    elif body or payload.keys() != _VERIFICATION:
        return invalid
    return body, directive, payload


def validate_verification(payload, *, host, participants, message_ids, file_ids):
    """Accept a single concrete question grounded in the evidence visible to the host."""
    if not isinstance(payload, dict) or payload.keys() != _VERIFICATION:
        return None
    target = payload["target"]
    if not isinstance(target, str) or target == host or target not in participants:
        return None
    result = {"target": target}
    for field, limit in (("question", QUESTION_LIMIT), ("impact", IMPACT_LIMIT)):
        if not isinstance(payload[field], str):
            return None
        value = payload[field].strip()
        if not 1 <= len(value) <= limit or not value.isprintable():
            return None
        result[field] = value
    for field, available in (("message_ids", message_ids), ("file_ids", file_ids)):
        ids = payload[field]
        if not isinstance(ids, list) or (field == "message_ids" and not ids):
            return None
        if any(type(i) is not int or i <= 0 for i in ids):
            return None
        unique = set(ids)
        if len(unique) != len(ids) or not unique.issubset(available):
            return None
        result[field] = ids.copy()
    return result
