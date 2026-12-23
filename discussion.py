"""Plan speaker turns. A moderator can use the summary slot to request one evidence check."""

import json
import re
from dataclasses import asdict, dataclass, field
from typing import List, Optional

from invitation import Invitation
from message_text import control_line
from moderation import split_signal, validate_verification


PARALLELISM = 3
MAX_FOLLOWUPS = 2

# Only unambiguous requests take a shortcut. The opening speaker can also
# recognize casual conversation and clarification requests in any language.
_STOP = re.compile(r"(?:先?停+(?:一下)?|停止(?:讨论)?|别聊了|暂停|打住|到此为止|stop)(?:[\s,，!！。.…~～]+|$)", re.I)
_CHAT = re.compile(
    r"(?:大家|各位|你们)?(?:hello|hi|hey|哈[喽啰]|嗨|你好|好|早上好|晚上好|早安|晚安|谢谢|多谢|thanks?|辛苦了|拜拜|再见|哈哈+|👋)"
    r"(?:大家|各位|你们|xdm|兄弟们|all|everyone|guys|啦|啊|呀|好|👋|[\s,，!！。~～])*",
    re.I)


def visible_draft(text):
    """Hold back even a split control line while the CLI is still generating it."""
    marker = control_line(text)
    if marker:
        return text[:marker.start()].rstrip()
    text = text.rstrip()
    before, _, tail = text.rpartition("\n")
    return before.rstrip() if "[[PP:".startswith(tail.lstrip().upper()) else text


@dataclass
class Moderation:
    """Per-turn constraints. A speaker may fill gaps but cannot relax them."""
    host: str
    fixed_host: bool = False
    no_summary: bool = False
    no_ask: bool = False
    sequential: bool = False
    hear_group: bool = False
    crosscheck: bool = False
    phase: str = ""
    verification: Optional[dict] = None
    questions: list = field(default_factory=list)
    excluded_hosts: list = field(default_factory=list)
    has_opinion: Optional[bool] = None  # Unknown only for schedules saved before this flag existed.

    @classmethod
    def for_request(cls, request):
        host = request.host or next((a for a in request.speakers if a not in request.excluded_hosts), "")
        return cls(host, bool(request.host), no_summary=request.summary is False, no_ask=request.crosscheck is False,
                   sequential=request.order == "serial", excluded_hosts=request.excluded_hosts,
                   hear_group=request.hear_group, crosscheck=request.crosscheck is True, has_opinion=False)

    def new_question(self, text):
        # One pinned input set per discussion. Preserve identifiers and
        # operators: "rows > 20" and "rows >= 20" are distinct checks.
        key = re.sub(r"\s+", " ", text.strip()).rstrip("。？?！! .")[-500:]
        if not key or key in self.questions:
            return False
        self.questions.append(key)
        return True


class IncompleteReply(ValueError):
    """The current slot has no usable public reply and must stay retryable."""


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
    moderation: Optional[Moderation] = None
    # Successful steps without public messages (e.g. PASS or a private check).
    input_notices: list = field(default_factory=list)

    @classmethod
    def start(cls, members, text, agents, sender, *, steps=None, output=""):
        if steps:
            return cls([s["agent"] for s in steps], "handoff", steps=steps)
        if not members:
            return cls([], "note")
        stop = _STOP.match(text) if sender == "you" else None
        if stop and stop.end() == len(text):
            return cls([], "stop")
        if sender != "you" and len(members) == 1:
            return cls(members, "direct", output=output)
        request = Invitation.parse(text, agents, members, allow_host=len(members) > 1 and not output)
        speakers = request.speakers
        if not speakers:
            return cls([], "stop")
        if len(speakers) == 1:
            return cls(speakers, "direct", output=output)
        if not output and len(text) <= 80 and _CHAT.fullmatch(text):
            return cls(speakers[:1], "chat")
        mode = "poll" if request.order == "poll" else "discuss"
        policy = None if output else Moderation.for_request(request)
        summary = ""
        if request.summary is True or (request.host and request.summary is None):
            summary = policy.host if policy else speakers[0]
        if stop and not output and mode == "discuss" and not summary:
            return cls(speakers[:1], "direct")
        return cls(list(speakers), mode, summary, output=output, moderation=policy)

    @classmethod
    def load(cls, row):
        if row["schedule"]:
            data = json.loads(row["schedule"])
            if data.get("moderation"):
                data["moderation"] = Moderation(**data["moderation"])
            return cls(**data)
        # Keep the execution history and pending steps of pre-upgrade turns.
        actors = json.loads(row["plan"])
        return cls(actors, "legacy", closing=len(actors) > 1 and actors[0] == actors[-1])

    def dump(self):
        return json.dumps(asdict(self), ensure_ascii=False)

    def stage(self, step):
        if self.mode == "handoff":
            return "handoff"
        if self.moderation and self.moderation.phase:
            return self.moderation.phase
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
        policy = self.moderation
        if policy and policy.phase:
            # Only a completed participant can stand in for the default host.
            # A named moderator and an explicit evidence check must never be reassigned.
            if policy.phase != "verify" and not policy.fixed_host and policy.host not in available:
                replacement = next((a for a in self.actors[:step]
                                    if a in available and a not in policy.excluded_hosts), None)
                if replacement:
                    policy.host = self.actors[step] = replacement
                    if self.summarize:
                        self.summarize = replacement
            return
        pending = [actor for actor in self.actors[step:] if actor in available]
        if not pending:
            # No substitute for the outstanding request. Leave it retryable.
            return
        if self.actors[step] != pending[0]:
            self.reply_to = ""
        self.actors[step:] = pending
        if policy:
            if policy.host not in available and not policy.fixed_host:
                policy.host = next((a for a in self.actors if a in available and a not in policy.excluded_hosts),
                                   policy.host)
                if self.summarize:
                    self.summarize = policy.host
        elif self.summarize and self.summarize not in available:
            self.summarize = pending[0] if len(self.actors) > 1 else ""

    def briefing(self, step, actor, members, opinions, files):
        """Snapshot exactly the evidence and eligible peers offered to this invocation."""
        policy = self.moderation
        if not policy:
            return None
        stage = self.stage(step)
        remaining = not policy.no_ask and self.followups < MAX_FOLLOWUPS
        return {
            "host": policy.host, "members": members, "summary": bool(self.summarize),
            "ask_target": self.actors[step + 1] if policy.sequential and step + 1 < len(self.actors) else "",
            "intent": stage == "first" or (stage == "poll" and actor == policy.host),
            "crosscheck": policy.crosscheck, "allow_ask": remaining and not policy.crosscheck,
            "can_verify": bool(stage == "moderate" and remaining and opinions and len(members) > 1),
            "verification": policy.verification,
            "message_ids": [m["id"] for m in opinions],
            "input_notices": [] if stage in ("poll", "verify") else self.input_notices,
            "files": [{k: f[k] for k in ("id", "path", "version")} for f in files] if policy.phase else [],
        }

    def _host_result(self, stage, body, directive, payload, briefing):
        """Only the first assessment may delegate. A check and final reply cannot recurse."""
        policy = self.moderation
        if stage == "moderate":
            check = None
            if directive == "verify" and briefing["can_verify"]:
                check = validate_verification(
                    payload, host=policy.host, participants=briefing["members"],
                    message_ids=briefing["message_ids"], file_ids=[f["id"] for f in briefing["files"]])
            if check and policy.new_question(check["question"]):
                policy.verification = check
                policy.phase = "verify"
                self.followups += 1
                self.actors.append(check["target"])
                return ""
            if not self.summarize:
                if directive not in ("pass", "end") and not check:
                    raise IncompleteReply("主持人未给出有效的核验请求或明确跳过，可以重试。")
                return ""
            if body.strip() and directive in ("", "end"):
                self.closing = True
                return body
            # Invalid instructions cannot start a check. Give a requested
            # conclusion its normal slot, with no further power to delegate.
        elif stage == "verify":
            if not body.strip():
                raise IncompleteReply("核验没有返回有效意见，可以重试核验。")
            if not self.summarize:
                return body
        else:
            if not body.strip():
                raise IncompleteReply("主持人没有返回有效结论，可以重试总结。")
            self.closing = True
            return body
        policy.phase = "close"
        self.actors.append(policy.host)
        return body if stage == "verify" else ""

    def accept(self, step, actor, answer, briefing=None):
        """Commit one completed slot. Unfinished slots remain retryable in the tail."""
        stage = self.stage(step)
        if self.moderation and briefing is None:
            briefing = self.briefing(step, actor, list(dict.fromkeys(self.actors)), [], [])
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
        answer, directive, payload = split_signal(answer)
        policy = self.moderation
        if policy and policy.phase:
            return self._host_result(stage, answer, directive, payload, briefing)
        if policy and not answer.strip() and directive in ("intent", "ask", "invalid", "verify"):
            raise IncompleteReply("本次发言只有调度信息，缺少答复，可以重试。")
        # An explicit request to hear independent views or get a synthesis
        # takes priority over an individual speaker's suggestion to end.
        if stage == "close":
            self.closing = bool(answer)
            return answer
        if self.mode == "legacy":
            return answer
        if policy and directive == "intent" and briefing["intent"]:
            if payload["decision"] and not policy.no_summary:
                self.summarize = policy.host
            if payload.get("crosscheck") and not (policy.no_ask or policy.no_summary):
                policy.crosscheck = True
            if payload.get("independent") and not policy.sequential:
                self.mode = "poll"
        elif directive == "pass":
            answer = ""
        elif (stage != "poll" and directive == "end" and (answer or step) and not self.summarize
              and not (policy and (policy.hear_group or policy.crosscheck))):
            del self.actors[step + 1:]
        elif (stage != "poll" and directive == "ask" and answer and self.followups < MAX_FOLLOWUPS
              and (not policy or briefing["allow_ask"])):
            target = payload["target"]
            # In an explicit sequence, a peer may address the next speaker
            # but cannot move a later speaker forward or insert another call.
            if (target in self.actors and target != actor
                    and (not policy or not briefing.get("ask_target") or target == briefing["ask_target"])
                    and (not policy or (target in briefing["members"] and policy.new_question(answer)))):
                if target in self.actors[step + 1:]:
                    self.actors.pop(self.actors.index(target, step + 1))
                self.actors.insert(step + 1, target)
                self.reply_to = actor
                self.followups += 1
                # If the final question goes back to the person summarizing,
                # let that person answer and close in the same invocation.
                if target == self.summarize and step + 2 == len(self.actors):
                    if policy:
                        policy.phase = "moderate"
                    else:
                        self.closing = True
        if policy and answer.strip():
            policy.has_opinion = True
        if step + 1 == len(self.actors):
            if policy:
                if policy.host and (self.summarize or (policy.crosscheck and policy.has_opinion
                                                        and self.followups < MAX_FOLLOWUPS)):
                    policy.phase = "moderate"
                    self.actors.append(policy.host)
            elif self.summarize:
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
