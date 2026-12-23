"""Portable citations for the files actually staged for one speaker."""

import re
from pathlib import Path
from urllib.parse import quote

from message_text import prose_matches


# Skip external URL tokens. A bare slash can follow a Chinese citation cue,
# but must not be a suffix of another directory.
_START = re.compile(r'//[^\s<>"，。；）]+|'
                    r"(?:\[([^\[\]\r\n]{1,500})\]\()?(?<![\w./:%#?=&+@!\\-])"
                    r"(?:[\u3400-\u9fff]+(?=file:///)|请?(?:[参详]?见|参考|查阅|位于|根据|在|据))?(file:///|/)")
# Chinese prose may follow a line number directly, but could extend a filename.
_LOCATION = re.compile(r"(?:(?:#L|:)([1-9][0-9]*)(?:-L?([1-9][0-9]*))?(?=[\u3400-\u9fff]|\W|\Z)|(?!\w))"
                       r"(?![/#?%&=+\\-]|\.\w|:\d)")
_PARTIAL_LOCATION = re.compile(r"(?:(?:#L?|:)[0-9]*(?:-L?[0-9]*)?)?\Z")
_OLD_RUN = re.compile(r"run-[a-z0-9_]{8}/")


def _uri_paths(path):
    """An unescaped %, # or ? in a URI cannot stand for a literal filename character."""
    encoded = quote(path)
    yield encoded
    if encoded != path and not re.search(r"[%#?]", path):
        yield path


class FileReferences:
    """Only compare strings. Never open or resolve a path supplied by a model."""

    def __init__(self, root, inputs, output="", destination="", *, legacy=False):
        self.legacy = legacy
        base = str(root) + "/"
        self.roots = (base, *("file://" + path for path in _uri_paths(base)))
        paths = {"in/" + name: "in/" + name for name in inputs}
        if output:
            paths["out/" + output] = "out/" + destination
        self.paths = sorted(paths.items(), key=lambda item: -len(item[0]))
        aliases = ((uri, target) for name, target in self.paths for uri in _uri_paths(name))
        self.uris = sorted(aliases, key=lambda item: -len(item[0]))

    def render(self, text, *, streaming=False):
        if "/" not in text or not self.paths:
            return text
        result, cursor = [], 0
        for token in prose_matches(_START, text):
            if not token[2]:
                continue
            label, start = token[1], token.start(2)
            begin = token.start() if label else start
            if begin < cursor:
                continue
            root = next((prefix for prefix in self.roots if text.startswith(prefix, start)), None)
            if not root:
                # Drafts are cumulative. Wait until a split path can be identified.
                if streaming and any(len(text) - start < len(p) and p.startswith(text[start:]) for p in self.roots):
                    return "".join(result) + text[cursor:begin]
                continue
            at = start + len(root)
            if self.legacy:
                run = _OLD_RUN.match(text, at)
                if not run:
                    continue
                at = run.end()
            choices = self.uris if root.startswith("file:") else self.paths
            for name, target in choices:
                if not text.startswith(name, at):
                    if streaming and len(text) - at < len(name) and name.startswith(text[at:]):
                        return "".join(result) + text[cursor:begin]
                    continue
                end = at + len(name)
                location = _LOCATION.match(text, end)
                if not location or (label and not text.startswith(")", location.end())):
                    if streaming and _PARTIAL_LOCATION.match(text, end):
                        return "".join(result) + text[cursor:begin]
                    continue
                cite = target
                if location[1]:
                    cite += ":" + location[1]
                    if location[2]:
                        cite += "-" + location[2]
                if label:
                    title = label.strip("`")
                    if title not in (target, target.split("/", 1)[1], Path(target).name) and not title.startswith(self.roots):
                        cite = f"{label}（{cite}）"
                result.extend((text[cursor:begin], cite))
                cursor = location.end() + bool(label)
                break
        return "".join(result) + text[cursor:] if cursor else text
