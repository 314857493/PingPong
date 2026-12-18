"""Plan speaker turns. A moderator can use the summary slot to request one evidence check."""

import json
import re
from dataclasses import asdict, dataclass, field
from typing import List, Optional

from moderation import CONTROL_LINE, split_signal, validate_verification


PARALLELISM = 3
MAX_FOLLOWUPS = 2

# Only unambiguous requests take a shortcut. The opening speaker can also
# recognize casual conversation and clarification requests in any language.
_STOP = re.compile(r"(?:先?停+(?:一下)?|停止(?:讨论)?|别聊了|暂停|打住|到此为止|stop)(?:[\s,，!！。.…~～]+|$)", re.I)
_CHAT = re.compile(
    r"(?:大家|各位|你们)?(?:hello|hi|hey|哈[喽啰]|嗨|你好|好|早上好|晚上好|早安|晚安|谢谢|多谢|thanks?|辛苦了|拜拜|再见|哈哈+|👋)"
    r"(?:大家|各位|你们|xdm|兄弟们|all|everyone|guys|啦|啊|呀|好|👋|[\s,，!！。~～])*",
    re.I)
_POLL = re.compile(r"各自|分别(?:说|谈|给|提|看|评|回答|发表)|(?:独立|并行)(?:思考|给|看|评|审|分析|回答|发言|检查)|"
                   r"先(?:独立|并行)(?=[，,、\s]|再)|各抒己见|"
                   r"各(?:说|给|提)|征求.{0,10}意见|大家怎么看|\bindependently\b|\bin parallel\b", re.I)
_SUMMARY = re.compile(
    r"(?:总结|归纳|汇总)(?!页|面板|按钮|模块|功能|接口|组件|字段|模板|文档|报告|表格|视图|卡片)|"
    r"(?:最后|给|形成|得出|达成|聊到|讨论到|直到|要有).{0,8}结论|定案|拍板|达成共识|"
    r"(?:再|最后|一起|帮我)(?:来|做个|做出)?决定|做(?:个|出)?决策|拿个?主意|最后.{0,6}给[^，,。！？\n]{0,12}建议|"
    r"\bsummari[sz]e\b|\bconsensus\b|\b(?:final (?:decision|recommendation)|reach a conclusion)\b", re.I)
# Restrict negation to the requested action. In particular “意见不一致时追问”
# asks for a check, and “不要追问，最后总结” still requires a conclusion.
_NEGATION = (r"(?:不用|无需|不必|不要|别|免去|不需要|禁止|不)"
             r"(?:你们|大家|另外|额外|自动|再|相互|互相|继续|做出?|给出?|最后|进行|直接|单独|任何|一个|作出?|最终|的|我|\s){0,4}")
_NO_SUMMARY = re.compile(_NEGATION + r"(?:总结|归纳|汇总|结论|定案|拍板|决策|决定|达成共识)|"
                         r"\bno summary\b|\b(?:do not|don't) summari[sz]e\b", re.I)
_CHECK = r"(?:追问|质询|核验|复核|核实|核对|交叉(?:验证|核验|复核|质询)|互相验证|相互验证|互相提问|互相讨论)"
_NO_ASK = re.compile(_NEGATION + _CHECK + r"|\bno follow[- ]?ups?\b", re.I)
_DISPUTE = r"(?:分歧|争议|异议|不一致)"
_CROSSCHECK = re.compile(r"质询|交叉(?:验证|核验|复核)|(?:互相|相互|依次|只)(?:验证|提问|核验|追问|复核)|"
                         r"(?:核对|核实|核验|复核)(?:一下)?(?:关键|主要)?" + _DISPUTE + "|" +
                         _DISPUTE + r".{0,10}" + _CHECK + r"|\bcross[- ]?examine\b", re.I)
_ONLY_VIEWS = re.compile(r"(?<!不要)(?<!别)(?<!不)只(?:要|需|听|想听|看|收集|给|提|说)(?:各自|不同|大家|你们|一下|的|个人|独立){0,4}"
                         r"(?:意见|观点|看法|建议|反馈)|\b(?:opinions|feedback) only\b", re.I)
_SERIAL = re.compile(r"(?:依次|先后|轮流|逐个)(?!核验|质询|复核)|顺序发言|不要并行|不要独立|\bsequentially\b", re.I)
_GROUP = re.compile(r"各位|大家|一起|所有人|每(?:个人|位)|都(?:说|谈|给|看|提)|多方|分别|互相|轮流|依次|各自")


def visible_draft(text):
    """Hold back even a split control line while the CLI is still generating it."""
    marker = CONTROL_LINE.search(text)
    if marker:
        return text[:marker.start()].rstrip()
    text = text.rstrip()
    before, _, tail = text.rpartition("\n")
    return before.rstrip() if "[[PP:".startswith(tail.lstrip().upper()) else text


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


def named_host(text, agents):
    """A role assignment selects a moderator, not the entire guest list."""
    names = {agent.name.casefold(): key for key, agent in agents.items()}
    names.update({key: key for key in agents})
    choices = "|".join(re.escape(a) for a in sorted(names, key=len, reverse=True))
    match = re.search(rf"(?:由|让|请|指定)\s*[@＠]?({choices})\s*(?:负责|来|担任)?主持(?!机制|功能|模式|流程)",
                      text, re.I | re.ASCII)
    if match:
        return names[match[1].casefold()], text[:match.start()] + " " + text[match.end():]
    return "", text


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

    @classmethod
    def for_request(cls, text, host, fixed, addressed_group):
        only_views = bool(_ONLY_VIEWS.search(text))
        no_ask = only_views or bool(_NO_ASK.search(text))
        return cls(host, fixed, no_summary=only_views or bool(_NO_SUMMARY.search(text)),
                   no_ask=no_ask, sequential=bool(_SERIAL.search(text)),
                   hear_group=addressed_group or only_views or bool(_GROUP.search(text)),
                   crosscheck=not no_ask and bool(_CROSSCHECK.search(text)))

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

    @classmethod
    def start(cls, members, text, agents, sender, *, steps=None, output=""):
        if steps:
            return cls([s["agent"] for s in steps], "handoff", steps=steps)
        if not members:
            return cls([], "note")
        stop = _STOP.match(text) if sender == "you" else None
        if stop and stop.end() == len(text):
            return cls([], "stop")
        host, invitation = named_host(text, agents) if len(members) > 1 and not output else ("", text)
        addressed_members = addressed(invitation, None, agents) if sender == "you" or len(members) > 1 else None
        speakers = addressed_members or members
        if host and host not in speakers:
            speakers = [*speakers, host]
        if len(speakers) == 1:
            return cls(speakers, "direct", output=output)
        if not output and len(text) <= 80 and _CHAT.fullmatch(text):
            return cls(speakers[:1], "chat")
        mode = "poll" if _POLL.search(text) else "discuss"
        policy = None
        if not output:
            policy = Moderation.for_request(text, host or speakers[0], bool(host), bool(addressed_members))
            if policy.sequential:
                mode = "discuss"
        summary = ""
        if (host or _SUMMARY.search(text)) and not (policy.no_summary if policy else _NO_SUMMARY.search(text)):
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
                replacement = next((a for a in self.actors[:step] if a in available), None)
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
                policy.host = next(a for a in self.actors if a in available)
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
            "intent": stage == "first" or (stage == "poll" and actor == policy.host),
            "crosscheck": policy.crosscheck, "allow_ask": remaining and not policy.crosscheck,
            "can_verify": bool(stage == "moderate" and remaining and opinions and len(members) > 1),
            "verification": policy.verification,
            "message_ids": [m["id"] for m in opinions],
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
            if (target in self.actors and target != actor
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
        if step + 1 == len(self.actors):
            if policy:
                if self.summarize or (policy.crosscheck and self.followups < MAX_FOLLOWUPS):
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
