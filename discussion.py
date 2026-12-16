"""Choose the next speakers without making a separate model call for routing."""

import json
import re
from dataclasses import dataclass, field
from typing import List


PARALLELISM = 3
MAX_FOLLOWUPS = 2

# Only unambiguous requests take a shortcut. The opening speaker can also
# recognize casual conversation and clarification requests in any language.
_STOP = re.compile(r"(?:先?停+(?:一下)?|停止(?:讨论)?|别聊了|暂停|打住|到此为止|stop)(?:[\s,，!！。.…~～]+|$)", re.I)
_CHAT = re.compile(
    r"(?:大家|各位|你们)?(?:hello|hi|hey|哈[喽啰]|嗨|你好|好|早上好|晚上好|早安|晚安|谢谢|多谢|thanks?|辛苦了|拜拜|再见|哈哈+|👋)"
    r"(?:大家|各位|你们|xdm|兄弟们|all|everyone|guys|啦|啊|呀|好|👋|[\s,，!！。~～])*",
    re.I)
_POLL = re.compile(r"各自|分别(?:说|谈|给|提|看|评|回答|发表)|独立(?:思考|给|看|评|分析|回答)|各抒己见|"
                   r"各(?:说|给|提)|征求.{0,10}意见|大家怎么看|\bindependently\b|\bin parallel\b", re.I)
_SUMMARY = re.compile(r"总结|归纳|汇总|(?:最后|给|形成|得出|达成).{0,6}结论|定案|拍板|达成共识|做(?:个|出)?决策|"
                      r"\bsummari[sz]e\b|\bconsensus\b", re.I)
_NO_SUMMARY = re.compile(r"(?:不用|无需|不必|不要|别|免去|不需要).{0,5}(?:总结|归纳|汇总|结论)|\bno summary\b", re.I)
_SIGNAL = re.compile(r"(?:^|\n)[ \t]*\[\[PP:([^\]\n]*)\]\][ \t]*$", re.I)


def visible_draft(text):
    """Hold back even a split control line while the CLI is still generating it."""
    before, _, tail = text.rstrip().rpartition("\n")
    token = tail.lstrip()[:5].upper()
    if "[[PP:".startswith(token):
        return before.rstrip()
    return text.rstrip()


def addressed(text, members, agents):
    """Resolve addresses before checking membership so a missed @ never becomes a broadcast."""
    aliases = {agent.name.casefold(): key for key, agent in agents.items()}
    aliases.update({key: key for key in agents})
    names = "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
    pattern = rf"({names})(?![\w/-])"
    # A leading address may be misspelled. Elsewhere only known names are
    # addresses: package scopes, decorators and email addresses are ordinary text.
    mentions = []
    address = rf"(?<![\w@])[@＠](?:{pattern}|([a-z][\w-]*)(?=[\s,:，：、!?！？。]|$))"
    for match in re.finditer(address, text, re.I | re.ASCII):
        if match[1]:
            mentions.append(aliases[match[1].casefold()])
        elif re.fullmatch(r"(?:请|请问|问问|让)?\s*", text[:match.start()]):
            mentions.append(match[2].lower())
    if mentions:
        return list(dict.fromkeys(mentions))
    prefix = re.match(rf"^(?:请|问问|请问|让)?\s*({pattern}(?:\s*(?:和|与|、|以及|还有|,|，)\s*{pattern})*)"
                      r"\s*(?=[,，:：]|你|帮|请|说说|怎么看|看看|回答|各自|分别|一起)", text, re.I | re.ASCII)
    if prefix:
        return list(dict.fromkeys(aliases[a.casefold()] for a in re.findall(pattern, prefix[1], re.I | re.ASCII)))
    return members


@dataclass
class Schedule:
    # This list is the execution order, not the saved membership of a room.
    actors: List[str]
    mode: str
    summarize: str = ""
    closing: bool = False
    followups: int = 0
    reply_to: str = ""
    steps: list = field(default_factory=list)
    output: str = ""

    @classmethod
    def start(cls, members, text, agents, sender, *, steps=None, output=""):
        if steps:
            return cls([s["agent"] for s in steps], "handoff", steps=steps)
        if not members:
            return cls([], "note")
        stop = _STOP.match(text) if sender == "you" else None
        if stop and stop.end() == len(text):
            return cls([], "stop")
        speakers = addressed(text, members, agents) if sender == "you" or len(members) > 1 else members
        if len(speakers) == 1:
            return cls(speakers, "direct", output=output)
        if not output and len(text) <= 80 and _CHAT.fullmatch(text):
            return cls(speakers[:1], "chat")
        summary = speakers[0] if _SUMMARY.search(text) and not _NO_SUMMARY.search(text) else ""
        mode = "poll" if _POLL.search(text) else "discuss"
        if stop and not output and mode == "discuss" and not summary:
            return cls(speakers[:1], "direct")
        return cls(list(speakers), mode, summary, output=output)

    @classmethod
    def load(cls, row):
        if row["schedule"]:
            return cls(**json.loads(row["schedule"]))
        # Keep the execution history and pending steps of pre-upgrade turns.
        actors = json.loads(row["plan"])
        return cls(actors, "legacy", closing=len(actors) > 1 and actors[0] == actors[-1])

    def dump(self):
        return json.dumps(vars(self), ensure_ascii=False)

    def stage(self, step):
        if self.mode == "handoff":
            return "handoff"
        if self.closing and step == len(self.actors) - 1:
            return "close"
        if self.mode == "poll":
            return "poll"
        if self.mode == "chat":
            return "chat"
        if len(self.actors) == 1:
            return "peer"
        if self.reply_to:
            return "followup"
        return "first" if step == 0 else "respond"

    def batch(self, step):
        size = PARALLELISM if self.stage(step) == "poll" else 1
        return self.actors[step:step + size]

    def refresh(self, step, available):
        """Keep completed slots and the original invitation intact when a member goes offline."""
        if self.mode not in ("discuss", "poll") or self.closing or self.output:
            return
        pending = [actor for actor in self.actors[step:] if actor in available]
        if not pending:
            # No substitute for the outstanding request. Leave it retryable.
            return
        if self.actors[step] != pending[0]:
            self.reply_to = ""
        self.actors[step:] = pending
        if self.summarize and self.summarize not in available:
            self.summarize = pending[0] if len(self.actors) > 1 else ""

    def accept(self, step, actor, answer):
        """Commit one completed slot. Unfinished slots remain retryable in the tail."""
        stage = self.stage(step)
        if stage == "poll":
            self.actors.insert(step, self.actors.pop(self.actors.index(actor, step)))
        if self.output:
            if step + 1 == len(self.actors) and self.summarize and not self.closing:
                self.actors.append(self.summarize)
                self.closing = True
            return answer
        if self.mode not in ("discuss", "poll", "legacy"):
            return answer
        self.reply_to = ""
        signal = _SIGNAL.search(answer.strip())
        directive = ""
        if signal:
            directive = signal[1].strip().lower()
            answer = answer.strip()[:signal.start()].strip()
        # An explicit request to hear independent views or get a synthesis
        # takes priority over an individual speaker's suggestion to end.
        if stage == "close":
            self.closing = bool(answer)
            return answer
        if self.mode == "legacy":
            return answer
        if directive == "pass":
            answer = ""
        elif stage != "poll" and directive == "end" and (answer or step) and not self.summarize:
            del self.actors[step + 1:]
        elif stage != "poll" and directive.startswith("ask ") and answer and self.followups < MAX_FOLLOWUPS:
            target = directive[4:].strip()
            if target in self.actors and target != actor:
                if target in self.actors[step + 1:]:
                    self.actors.pop(self.actors.index(target, step + 1))
                self.actors.insert(step + 1, target)
                self.reply_to = actor
                self.followups += 1
                # If the final question goes back to the person summarizing,
                # let that person answer and close in the same invocation.
                if target == self.summarize and step + 2 == len(self.actors):
                    self.closing = True
        if step + 1 == len(self.actors) and self.summarize:
            self.actors.append(self.summarize)
            self.closing = True
        return answer


def participants(row):
    # Older rows stored the entire outward and return sequence in plan.
    return list(dict.fromkeys(json.loads(row["plan"])))


def discussion_members(sender, invited):
    """A direct client invitation stores only its recipient. Include both sides on a web follow-up."""
    if len(invited) == 1 and sender != "you" and sender not in invited:
        return [sender, *invited]
    return invited
