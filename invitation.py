"""Parse a user's invitation without modifying the roster, messages or durable schedule."""

import re
from dataclasses import dataclass
from typing import Optional

from invitation_text import routing_text


# Negation belongs to one directive. “分别” is never a negative “别”.
_NEGATION = (r"(?:不用|无需|不必|不要|不想|不希望|(?<!分)别|免去|不需要|禁止|勿|不)"
             r"(?:你们|大家|另外|额外|自动|先|再|相互|互相|继续|做出?|给出?|最后|进行|直接|单独|任何|一个|作出?|最终|的|我|\s){0,4}")
_CHANGE = re.compile(r"(?:改为|改成|改用|改回|换成|还是|改(?=请|让|由))(?:请|让|由|大家|先|\s){0,4}$")
_CLAUSES = re.compile(r"[,，。；;！!？?\n]|然后|随后|之后|最后")
_ACTION = re.compile(r"(?P<later>追问|质询|核验|复核|核实|核对|验证|提问|总结|汇总|归纳)|"
                     r"发言|初评|评审|交流|讨论|分析|检查|回答|发表|说说|给意见")
_QUALIFIER = re.compile(r"\s*(?:时|的?时候|阶段|环节|期间)\s*(?:请|要求)?\s*")
_ORDER = re.compile(
    rf"(?P<negative>{_NEGATION}|\b(?:do not|don't|not)\s+)?(?:"
    r"(?P<serial>依次|先后|轮流|逐个|顺序发言|串行(?=\s*(?:发言|评审|交流|讨论|回答|进行|$))|\bsequentially\b)|"
    r"(?P<parallel>(?:各自|分别)?(?:并行|独立)(?=\s*(?:思考|给|看|评|初评|审|分析|回答|发言|检查|交流|讨论|进行|"
    r"核验|核对|追问|质询|再|吧|并|$))|\bindependently\b|\bin parallel\b)|"
    r"(?P<views>各自|分别(?=说|谈|给|提|看|评|回答|发表|发言|讨论|分析|检查|$)|各抒己见|各(?:说|给|提)|"
    r"征求.{0,10}意见|大家怎么看))", re.I)


def _changed(text, start):
    return _CHANGE.search(text, max(0, start - 20), start)


def _opening_orders(clause):
    """Associate each order with its action before applying it to the first speakers."""
    actions = iter(_ACTION.finditer(clause))
    previous, following = None, next(actions, None)
    for cue in _ORDER.finditer(clause):
        while following and following.start() < cue.start():
            previous, following = following, next(actions, None)
        # “依次追问” qualifies the following action. “追问时依次发言”
        # and “追问不要并行” describe the preceding phase.
        action = following
        if (not following or re.match(r"\s*(?:再|接着|并)", clause[cue.end():following.start()])
                or (previous and _QUALIFIER.fullmatch(clause, previous.end(), cue.start()))):
            action = previous
        if action and action["later"]:
            continue
        explicit = not cue["views"] or cue["negative"] or _changed(clause, cue.start())
        serial = bool(cue["serial"]) != bool(cue["negative"])
        yield bool(explicit), "serial" if serial else "poll"


def initial_order(text):
    # A general request for views does not cancel “依次”. At equal specificity
    # the latest instruction wins, including an explicit change of mind.
    explicit, order = False, ""
    for clause in _CLAUSES.split(text):
        for strong, value in _opening_orders(clause):
            if strong or not explicit:
                explicit, order = strong, value
    return order


_SUMMARY = re.compile(
    r"(?:总结|归纳|汇总)(?!页|面板|按钮|模块|功能|接口|组件|字段|模板|文档|报告|表格|视图|卡片)|"
    r"(?:最后|给|形成|得出|达成|聊到|讨论到|直到|要有).{0,8}结论|定案|拍板|达成共识|"
    r"(?:再|最后|一起|帮我)(?:来|做个|做出)?决定|做(?:个|出)?决策|拿个?主意|最后.{0,6}给[^，,。！？\n]{0,12}建议|"
    r"\bsummari[sz]e\b|\bconsensus\b|\b(?:final (?:decision|recommendation)|reach a conclusion)\b", re.I)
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
_GROUP = re.compile(r"各位|大家|一起|所有人|每(?:个人|位)|都(?:说|谈|给|看|提)|多方|分别|互相|轮流|依次|各自")


def _hosts(text, aliases, names):
    """Naming a host keeps the rest of the group and does not exclude them from speaking."""
    assignment = re.compile(
        rf"(?P<before>{_NEGATION})?(?:(?:由|让|请|指定)\s*[@＠]?|(?<![\w@])[@＠]?)(?P<who>{names})\s*"
        rf"(?P<after>{_NEGATION})?(?:负责|来|担任)?(?P<role>主持|总结|汇总|归纳)(?!机制|功能|模式|流程)", re.I | re.ASCII)
    roles = {}

    def assign(match):
        allowed = not (match["before"] or match["after"])
        if allowed and match["role"] != "主持":
            return match[0]  # A direct request to summarize remains a direct invitation.
        key = aliases[match["who"].casefold()]
        roles.pop(key, None)
        roles[key] = allowed
        return " "

    prompt = assignment.sub(assign, text)
    host = next((key for key in reversed(roles) if roles[key]), "")
    return host, prompt, [key for key in roles if not roles[key]]


_VOICE = r"(?:发言|回答|参与|参加|回应|回复|说话|开口|加入)"
_SKIP_BEFORE = re.compile(_NEGATION + r"(?:让|请|邀请|指定)?\s*$")
_SKIP_AFTER = re.compile(r"(?:本轮|这次|请|先|\s){0,6}" + _NEGATION + _VOICE)
_SPEAK = re.compile(r"\s*" + _VOICE)
_REFERENCE = re.compile(r"\s*的(?:观点|意见|建议|看法|答复|回答)")
_LEADING = re.compile(r"(?:请|请问|问问|让)?\s*")


def _address_groups(pattern, text):
    """Apply a direction to a coordinated group such as '不要让 @A 和 @B 参与'."""
    group = []
    for match in re.finditer(pattern, text, re.I | re.ASCII):
        if group and text[group[-1].end():match.start()].strip() not in ("", "和", "与", "、", "以及", "还有"):
            yield group
            group = []
        group.append(match)
    if group:
        yield group


def _addresses(text, aliases, names):
    pattern = rf"({names})(?![\w/-])"
    # Unknown leading addresses must reach membership validation. Elsewhere,
    # package scopes, decorators and email addresses are ordinary text.
    address = rf"(?<![\w@])[@＠](?:{pattern}|([a-z][\w-]*)(?=[\s,:，：、!?！？。]|$))"
    mentions, excluded = None, set()
    for group in _address_groups(address, text):
        start, end = group[0].start(), group[-1].end()
        if mentions is not None and _REFERENCE.match(text, end):
            continue
        change = _changed(text, start)
        direct = change or _LEADING.fullmatch(text, 0, start)
        keys = [aliases[m[1].casefold()] if m[1] else m[2].lower() for m in group if m[1] or direct]
        if not keys:
            continue
        if (_SKIP_AFTER.match(text, end) or
                (_SPEAK.match(text, end) and _SKIP_BEFORE.search(text, max(0, start - 30), start))):
            excluded.update(keys)
            if mentions is not None:
                for key in keys:
                    mentions.pop(key, None)
            continue
        if change or mentions is None:
            mentions = {}
        excluded.difference_update(keys)
        mentions.update(dict.fromkeys(keys))
    if mentions is not None:
        return list(mentions), excluded  # An explicitly emptied list must never broadcast.
    prefix = re.match(rf"^(?:请|问问|请问|让)?\s*({pattern}(?:\s*(?:和|与|、|以及|还有|,|，)\s*{pattern})*)"
                      r"\s*(?=[,，:：]|你|帮|请|说说|怎么看|看看|回答|各自|分别|一起)", text, re.I | re.ASCII)
    if prefix:
        matched = re.findall(pattern, prefix[1], re.I | re.ASCII)
        return list(dict.fromkeys(aliases[a.casefold()] for a in matched)), excluded
    return None, excluded


@dataclass(frozen=True)
class Invitation:
    """None leaves room for the first speaker to clarify the user's intent."""
    speakers: list
    host: str
    excluded_hosts: list
    order: str
    summary: Optional[bool]
    crosscheck: Optional[bool]
    hear_group: bool

    @classmethod
    def parse(cls, text, agents, members, *, allow_host):
        text = routing_text(text)
        aliases = {agent.name.casefold(): key for key, agent in agents.items()}
        aliases.update({key: key for key in agents})
        names = "|".join(re.escape(a) for a in sorted(aliases, key=len, reverse=True))
        host, text, excluded_hosts = _hosts(text, aliases, names) if allow_host else ("", text, [])
        invited, excluded = _addresses(text.lstrip(" ,，。；;"), aliases, names)
        speakers = [key for key in (members if invited is None else invited) if key not in excluded]
        if host in excluded:
            host = ""
        if host and host not in speakers:
            speakers.append(host)

        only = max((m.end() for m in _ONLY_VIEWS.finditer(text)), default=0)

        def requested(positive, negative):
            # Do not count a positive keyword inside its own negation.
            stop = max(only, max((m.end() for m in negative.finditer(text)), default=0))
            if positive.search(text, stop):
                return True
            return False if stop else None

        order = initial_order(text)
        hear_group = bool(invited or excluded or order or only or _GROUP.search(text))
        return cls(speakers, host, excluded_hosts, order, requested(_SUMMARY, _NO_SUMMARY),
                   requested(_CROSSCHECK, _NO_ASK), hear_group)
