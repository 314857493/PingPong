"""Markdown examples are content, never invitations, private signals or file boundaries."""

import re


_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)", re.MULTILINE)
_CONTROL = re.compile(r"^[ \t]*\[\[PP:", re.I | re.MULTILINE)
_INLINE = re.compile(r"`+[^`\n]+`+")


def _outside_fences(text, *, unclosed_as_text=False):
    """Yield offsets in the original text so delivery bytes and CRLFs remain intact."""
    start, fence = 0, ""
    if "```" in text or "~~~" in text:
        for match in _FENCE.finditer(text):
            token, info = match.groups()
            if fence:
                if token.startswith(fence) and not info.strip():
                    start, fence = match.end(), ""
            elif token[0] != "`" or "`" not in info:
                yield start, match.start()
                start = match.start()
                fence = token
    if not fence or unclosed_as_text:
        yield start, len(text)


def instruction_lines(text):
    """Ignore examples for routing while preserving actual paragraph breaks."""
    for start, end in _outside_fences(text):
        # After a closing fence the first line break belongs to that fence.
        lines = text[start:end].splitlines()
        for line in lines[1 if start else 0:]:
            if not line.strip():
                yield ""
            else:
                visible = _INLINE.sub(" ", line)
                if visible.strip():
                    yield visible


def prose_matches(pattern, text, *, unclosed_as_text=False):
    for start, end in _outside_fences(text, unclosed_as_text=unclosed_as_text):
        yield from pattern.finditer(text, start, end)


def control_line(text):
    return next(prose_matches(_CONTROL, text), None)
