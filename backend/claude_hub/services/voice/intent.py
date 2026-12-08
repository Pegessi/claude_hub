"""Two-stage turn-taking & barge-in intent engine for Chat voice mode.

Stage 1 (``decide_utterance``): deterministic 0 ms acoustic + lexical gate that
rejects non-speech events, ASR silence hallucinations, listener backchannels,
low-energy fragments and playback echoes while immediately routing explicit
stops and clear assistant-directed barge-ins.

Stage 2 (``classify_barge_in`` / ``make_llm_barge_in_classifier``): bounded
low-latency zero-thinking semantic LLM classifier for ambiguous overlapping
speech (e.g. room side-talk vs unaddressed follow-ups), safely falling back to
``"confirm"`` on timeout or error.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Awaitable, Callable, Dict, Literal, Optional

import httpx

from ..proxy_rules import create_async_client
from .llm import LLMEndpoint, VoiceLLMError, _openai_supports_reasoning_effort, _sse_data

IntentAction = Literal["ignore", "stop", "send", "confirm"]
BargeInClassifier = Callable[[str, str], Awaitable[Optional[IntentAction]]]


@dataclass(frozen=True)
class UtteranceDecision:
    action: IntentAction
    text: str = ""
    reason: str = ""


BARGE_IN_SYSTEM_PROMPT = (
    "Classify speech captured by the microphone WHILE the AI coding/voice assistant is speaking:\n"
    "- INTERRUPT: User intentionally addresses or interrupts the assistant (follow-up question, "
    "topic shift or short noun-phrase prompt about the ongoing discussion, feedback on how the "
    "assistant is speaking/behaving, correction, answer to assistant's question, or task instruction).\n"
    "- STOP: User only wants the assistant to stop or pause speaking right now.\n"
    "- IGNORE: Background noise, ASR garbage, TV/video/music, talking to another human in the "
    "room (food, delivery, doors, unrelated phone call), or meaningless self-mutter.\n"
    "- CONFIRM: Genuinely ambiguous fragment where intent cannot be told safely.\n"
    "Output ONLY one word: INTERRUPT, STOP, IGNORE, or CONFIRM."
)

_NON_SPEECH_TAG = re.compile(
    r"<\|(?:\s*(?:Laughter|Cough|Applause|Noise|Cry|Sneeze|Breath)\s*)\|>",
    re.I,
)
_MUSIC_TAG = re.compile(r"<\|(?:\s*(?:BGM|Music)\s*)\|>", re.I)
_ANY_SENSEVOICE_TAG = re.compile(r"<\|[^|>]+?\|>")
_BRACKET_NOISE = re.compile(
    r"(?:\[(?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸|music|laughter|applause|cough|noise|sigh|breath)\]"
    r"|\((?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸|music|laughter|applause|cough|noise|sigh|breath)\)"
    r"|（(?:音乐|笑声?|掌声|咳嗽|噪音|杂音|叹气|呼吸)）"
    r"|♪[^♪]*♪|[♪♫]+)",
    re.I,
)

_ASR_HALLUCINATIONS = frozenset(
    {
        "字幕",
        "字幕制作",
        "谢谢观看",
        "谢谢大家观看",
        "感谢观看",
        "感谢收看",
        "请不吝点赞订阅",
        "请不吝点赞订阅转发打赏支持明镜与点点栏目",
        "字幕由amara org社区提供",
        "字幕由 amara org 社区提供",
        "优优独播剧场",
        "thank you for watching",
        "thanks for watching",
        "subtitles by",
    }
)
_COMPACT_HALLUCINATIONS = frozenset(
    {
        "字幕",
        "字幕制作",
        "谢谢观看",
        "谢谢大家观看",
        "感谢观看",
        "感谢收看",
        "请不吝点赞订阅",
        "字幕由amaraorg社区提供",
        "优优独播剧场",
    }
)

_OVERLAP_BACKCHANNELS = frozenset(
    {
        "嗯",
        "嗯嗯",
        "嗯哼",
        "啊",
        "啊啊",
        "哦",
        "哦哦",
        "噢",
        "呃",
        "额",
        "唉",
        "哎",
        "哈",
        "哈哈",
        "呵",
        "呵呵",
        "咳",
        "咳咳",
        "唔",
        "呐",
        "呀",
        "um",
        "uh",
        "uhh",
        "umm",
        "ah",
        "oh",
        "hm",
        "hmm",
        "mhm",
        "uhhuh",
        "uh huh",
        "yeah",
        "yep",
        "mm",
        "mmm",
    }
)

_ZH_FILLER = r"(?:嗯|啊|哎|诶|唉|好|好的|好了|行|行了|可以|算了|那|你|先|请|那你|你先|麻烦)"
_ZH_PARTICLE = r"(?:吧|啊|呀|了|哈|好吗|好不好|一[下吓]|以下)?"
_ZH_STOP = (
    r"(?:停(?:一[下吓]|以下|一停|下来|止|止播报)?|暂停(?:一[下吓]|以下|播报)?|别(?:说|念|讲|读|播)了"
    r"|不用(?:说|念|讲|读|播)了|先别(?:说|念|讲|读|播)了?|等(?:等|一[下吓]|以下|一等)?|打住)"
)
# Phrases that mean "stop talking" only while the assistant is speaking.
_ZH_ENOUGH = r"(?:够[了累]|好了好了|行了行了|可以了|安静(?:一[下吓]|以下)?|闭嘴)"
_EN_FILLER = r"(?:ok|okay|hey|please|uh|um|so|alright)"
_EN_STOP = r"(?:stop(?: speaking| talking| reading)?|pause|wait|hold on)"
_EN_ENOUGH = r"(?:enough|that s enough|thats enough|shut up|be quiet|quiet)"
_EN_TAIL = r"(?: please| now| right now| a second| a moment| for a (?:second|moment))?"


def _stop_grammar(zh_core: str, en_core: str) -> re.Pattern[str]:
    return re.compile(
        rf"^(?:{_ZH_FILLER}\s*)*(?:{zh_core}\s*)+{_ZH_PARTICLE}$"
        rf"|^(?:{_EN_FILLER}\s+)*(?:{en_core}\s*)+{_EN_TAIL}$",
        re.I,
    )


_STOP = _stop_grammar(_ZH_STOP, _EN_STOP)
_STOP_WHILE_SPEAKING = _stop_grammar(f"(?:{_ZH_STOP}|{_ZH_ENOUGH})", f"(?:{_EN_STOP}|{_EN_ENOUGH})")

_WAKE_ADDRESS = re.compile(
    r"^(?:" r"(?:hey|hi|okay|ok)[,，\s]+(?:assistant|fairy|claude|dot|ted|agent)\b[,，：:\s]*\S"
    # Recognition often drops the comma and confuses 助手 with homophones
    # such as 助授/助首, so the Chinese address needs no separator.
    r"|(?:嘿|喂|你好|嗨)?[,，\s]*(?:小?[助住入駐][手首授守]|[泰太特]德|[菲费法飞][莉丽]|[多到]特)[,，：:\s]*\S"
    r"|(?:(?:嘿|喂|你好|嗨)[,，\s]*)?(?:Fairy|Claude|Dot|Ted|Agent|Assistant)(?:[,，：:\s]+|(?=[\u4e00-\u9fff]))\S"
    r")",
    re.I,
)

# Stop/wait/correction opener followed by an actual redirect/instruction.
# "等一下/等等" require a pause separator so "等一下再合并" stays uncertain.
_ZH_STOP_REDIRECT = re.compile(
    r"^(?:(?:嗯|啊|哎|好|好的|那)[,，、\s]*)?(?:"
    r"(?:等(?:一[下吓]|以下)|等等|先等等|等一等|先停)[,，、。！!：:\s]+(.+)"
    r"|(?:停(?:一[下吓]|以下)|先停(?:一[下吓]|以下)|暂停(?:一[下吓]|以下)|先别说了?|别说了|不用说了|别念了|不用念了|打住"
    r"|不对|不是这样|不是这个|不是那个意思|不是这个意思|不是说这个"
    r"|其实(?:我是|我想|不是|我要)|我是(?:说|想问|想说)|我的意思是"
    r"|慢着|换个方案|我想补充|我有个问题|我想(?:问|说|确认|知道))[,，、。！!：:\s]*(.+)"
    r")$"
)
_EN_STOP_REDIRECT = re.compile(
    r"^(?:(?:ok|okay|hey|um|uh)\s+)?(?:"
    r"(?:stop(?: speaking| talking| reading)?|pause)[,，:：]\s*(.+)"
    r"|(?:wait|hold on|actually)[,，\s]+(.+)"
    r")$",
    re.I,
)

_TASK_DIRECTED = re.compile(
    r"^(?:"
    r"(?:请?帮我|你帮我|先帮我|直接帮我|麻烦你|麻烦帮我|请你|你看看|你看下|你看一下|请问|想问一下|问一下)\s*\S+"
    r"|(?:(?:你|请|帮我|先)把.+改成.+|把(?!这个|那个|它|他|她|快递|外卖).+改成.+)"
    r"|(?:那?(?:先|直接)?)?(?:换成|切到|切换到|改成用|改用)\s*\S+"
    r"|(?:那(?:个)?\s*)?(?:为什么|怎么会|能不能|可不可以)\s*\S+"
    r"|你(?:刚才|刚刚|现在|这里|这边)?(?:说的|讲的|提到的|怎么|能|可以|觉得|认为|知道|支持)\S+"
    r"|(?:首先|第一(?:点|个)?|然后还有(?:就是)?|还有就是|另外就是|再问一下|顺便问一下)[,，、\s]*\S{3,}"
    r"|(?:(?:hey|um|uh)\s+)?(?:can you|could you|would you"
    r"|please(?!\s+(?:stop|pause|wait|hold)\b)|switch to|change\s+.+\s+to)\s+\S+"
    r")",
    re.I,
)

_SHORT_ANSWER = re.compile(
    r"[是好行对不要有可]|yes|no|ok|okay|sure|yep|nope|yeah|go|continue|retry|[a-d]|\d{1,3}"
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# Common Mandarin ASR homophone groups used only for sliding-window echo matching.
_HOMOPHONE_GROUPS = (
    "例力立利历粒丽",
    "照兆罩召赵",
    "支枝知之只织汁",
    "试式事是室市视释势世",
    "测侧策册厕",
    "端段短断缎",
    "合和盒核河何",
    "并病柄摒",
    "更耕庚羹",
    "新心辛欣薪馨",
    "建件见键渐剑舰",
    "检简剪减捡碱",
    "议意义益异译亿艺忆",
    "查察茶叉茬",
    "败拜稗",
    "失施师诗湿狮",
    "原源员圆缘元园援",
    "因音阴茵姻",
    "完玩顽丸纨",
    "整正证政症郑",
    "决绝觉角掘崛",
    "主煮嘱柱助住驻注祝",
    "分纷芬吩氛",
    "快块筷会侩",
    "过锅郭果裹",
    "期欺漆戚七凄栖",
    "码马吗骂蚂",
    "型行形星刑邢",
    "署数属鼠暑黍",
    "库酷裤喾",
    "迁千签铅谦牵",
    "移疑仪宜姨夷遗",
    "志制治致质置智秩帜",
    "报抱暴爆豹鲍",
    "错措挫锉",
    "成城程乘盛承诚",
    "功攻工公宫弓恭",
    "通痛桶统筒",
    "单担丹耽眈",
)
_HOMOPHONE_MAP = {ch: group[0] for group in _HOMOPHONE_GROUPS for ch in group[1:]}


def _phonetic_skeleton(text: str) -> str:
    return "".join(_HOMOPHONE_MAP.get(ch, ch) for ch in text)


def _normalize(text: str) -> str:
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text).strip().casefold()
    # Recognition varies sentence-final particles (够勒/好嘞); compare them as 了.
    return re.sub(r"[嘞勒啦喽咧喇]", "了", text)


def _clean_utterance(text: str) -> tuple[str, bool, bool, bool]:
    """Return ``(cleaned, rejected_event, music_background, had_markup)``."""
    if _NON_SPEECH_TAG.search(text):
        return "", True, False, True
    music_bg = bool(_MUSIC_TAG.search(text))
    cleaned = _MUSIC_TAG.sub(" ", text)
    had_markup = music_bg
    if _ANY_SENSEVOICE_TAG.search(cleaned):
        had_markup = True
        cleaned = _ANY_SENSEVOICE_TAG.sub(" ", cleaned)
    if _BRACKET_NOISE.search(cleaned):
        had_markup = True
        cleaned = _BRACKET_NOISE.sub(" ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned, False, music_bg, had_markup


def _exact_echo(normalized: str, spoken: str) -> bool:
    if not normalized or not spoken:
        return False
    if normalized.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])", spoken))
    if normalized in spoken:
        return True
    compact = normalized.replace(" ", "")
    return len(compact) >= 2 and compact in spoken.replace(" ", "")


def _is_echo(normalized: str, spoken: str) -> bool:
    """Match exact, fuzzy edit-distance, and CJK-homophone playback echoes."""
    if _exact_echo(normalized, spoken):
        return True
    compact = normalized.replace(" ", "")
    compact_spoken = spoken.replace(" ", "")
    if len(compact) < 3 or not compact_spoken:
        return False
    if len(normalized) >= 4:
        for size in range(len(normalized), min(len(spoken), len(normalized) + 4) + 1):
            for start in range(max(0, len(spoken) - size) + 1):
                window = spoken[start : start + size]
                if SequenceMatcher(None, normalized, window, autojunk=False).ratio() >= 0.72:
                    return True
    cjk_count = len(_CJK_RE.findall(compact))
    n = len(compact)
    if cjk_count >= 3 and len(compact_spoken) >= n:
        skel = _phonetic_skeleton(compact)
        spoken_skel = _phonetic_skeleton(compact_spoken)
        if skel in spoken_skel:
            return True
        if n >= 4:
            target_counts = Counter(compact)
            for start in range(len(compact_spoken) - n + 1):
                win = compact_spoken[start : start + n]
                overlap = sum((target_counts & Counter(win)).values())
                if overlap / n >= 0.75:
                    return True
                if (
                    SequenceMatcher(
                        None, skel, spoken_skel[start : start + n], autojunk=False
                    ).ratio()
                    >= 0.80
                ):
                    return True
    return False


def _is_pure_stop(normalized: str, *, overlapping: bool) -> bool:
    return bool(
        _STOP.fullmatch(normalized) or (overlapping and _STOP_WHILE_SPEAKING.fullmatch(normalized))
    )


def _is_single_filler_noise(normalized: str) -> bool:
    return (
        len(_CJK_RE.findall(normalized)) < 2
        and len(normalized.split()) < 2
        and not _SHORT_ANSWER.fullmatch(normalized)
    )


def _is_stop_redirect_compound(cleaned: str) -> bool:
    zh_match = _ZH_STOP_REDIRECT.match(cleaned)
    if zh_match is not None:
        tail = zh_match.group(1) or zh_match.group(2) or ""
        tail_norm = _normalize(tail)
        tail_compact = tail_norm.replace(" ", "")
        if len(tail_compact) >= 3 and not _is_pure_stop(tail_norm, overlapping=True):
            return True
    en_match = _EN_STOP_REDIRECT.match(cleaned)
    if en_match is not None:
        tail = en_match.group(1) or en_match.group(2) or ""
        tail_norm = _normalize(tail)
        if len(tail_norm.replace(" ", "")) >= 3 and not _is_pure_stop(tail_norm, overlapping=True):
            return True
    return False


def decide_utterance(
    text: str,
    *,
    overlapping: bool,
    spoken_text: str = "",
    background: bool = False,
    speech_rms: Optional[float] = None,
    duration_seconds: Optional[float] = None,
) -> UtteranceDecision:
    music_background = bool(getattr(text, "background", False))
    cleaned, rejected_event, tag_music_bg, had_markup = _clean_utterance(str(text))
    if rejected_event:
        return UtteranceDecision("ignore", reason="non_speech_event")
    music_background = music_background or tag_music_bg

    normalized = _normalize(cleaned)
    if not normalized:
        return UtteranceDecision("ignore", reason="non_speech_event" if had_markup else "empty")
    compact = normalized.replace(" ", "")

    if normalized in _ASR_HALLUCINATIONS or compact in _COMPACT_HALLUCINATIONS:
        return UtteranceDecision("ignore", reason="asr_hallucination")
    if (
        normalized == "you"
        and overlapping
        and (
            (duration_seconds is not None and duration_seconds < 0.45)
            or background
            or music_background
        )
    ):
        return UtteranceDecision("ignore", reason="asr_hallucination")

    # Check exact echo before commands: the assistant may itself say "stop" or an
    # address phrase. Short complete echoes need the same protection.
    spoken = _normalize(spoken_text)
    if overlapping and spoken and _exact_echo(normalized, spoken):
        return UtteranceDecision("ignore", reason="echo")

    if overlapping and normalized in _OVERLAP_BACKCHANNELS:
        return UtteranceDecision("ignore", reason="backchannel_or_filler")
    if overlapping and speech_rms is not None and speech_rms < 0.012 and len(compact) <= 2:
        return UtteranceDecision("ignore", reason="low_energy_noise")

    if (
        overlapping
        and spoken
        and not _WAKE_ADDRESS.match(cleaned)
        and not _is_pure_stop(normalized, overlapping=True)
        and _is_echo(normalized, spoken)
    ):
        return UtteranceDecision("ignore", reason="echo")

    # Distant / attenuated background talk must never auto-send or auto-stop.
    if background:
        if len(compact) <= 4 or _is_single_filler_noise(normalized):
            return UtteranceDecision("ignore", reason="background_noise")
        return UtteranceDecision("confirm", cleaned, reason="background_attenuated")

    if _is_pure_stop(normalized, overlapping=overlapping):
        return UtteranceDecision("stop", cleaned, reason="explicit_stop")

    # Noise often decodes as one filler word ("The.", "嗯"), but one-word answers
    # to a question ("是", "yes", "A", "2") are real input.
    if _is_single_filler_noise(normalized):
        return UtteranceDecision("ignore", reason="single_filler_noise")

    if not overlapping:
        return UtteranceDecision("send", cleaned, reason="idle_speech")

    if _WAKE_ADDRESS.match(cleaned):
        return UtteranceDecision("send", cleaned, reason="wake_address")

    if not music_background:
        if _is_stop_redirect_compound(cleaned):
            return UtteranceDecision("send", cleaned, reason="stop_and_redirect")
        if _TASK_DIRECTED.match(cleaned):
            return UtteranceDecision("send", cleaned, reason="task_directed")

    return UtteranceDecision("confirm", cleaned, reason="ambiguous_overlap")


def speech_intent(text: str, *, overlapping: bool, spoken_text: str = "") -> IntentAction:
    return decide_utterance(text, overlapping=overlapping, spoken_text=spoken_text).action


_OPEN_PUNCT_TAIL = re.compile(r"[，,、…—:：；;\-]\s*$")
_MULTI_CHAR_DANGLING_TAIL = re.compile(
    r"(?:对于|关于|至于|按照|根据|通过|除了|因为|由于|所以|因此|但是|可是|不过|然而"
    r"|虽然|尽管|如果|假如|要是|只要|只有|除非|无论|不管|既然|哪怕|即使"
    r"|而且|并且|或者|以及|接着|然后|同时|另外|此外|否则|不然"
    r"|就是|而是|算是|像是|都是|也是|只是|还有|比如|比如说|例如"
    r"|就是说|也就是说|想问|想说|问一下|说一下|说到|提到|讲到"
    r"|想要|打算|准备|需要|应该|希望|觉得|感觉|认为|以为)$"
)
_SINGLE_CHAR_DANGLING_TAIL = re.compile(r"[和跟与把被给让按往向从比对用在的]$")
_COMPLETE_DISYLLABIC_TAILS = (
    "好的",
    "是的",
    "对的",
    "行的",
    "可以的",
    "没问题的",
    "真的",
    "挺好的",
    "一定的",
    "当然的",
    "目的",
    "标的",
    "有的",
    "没的",
    "温和",
    "饱和",
    "总和",
    "求和",
    "附和",
    "调和",
    "脚跟",
    "参与",
    "赠与",
    "把握",
    "握把",
    "植被",
    "棉被",
    "供给",
    "补给",
    "转让",
    "礼让",
    "按钮",
    "以往",
    "向往",
    "方向",
    "意向",
    "倾向",
    "偏向",
    "自从",
    "服从",
    "遵从",
    "对比",
    "相比",
    "同比",
    "环比",
    "评比",
    "不对",
    "面对",
    "针对",
    "反对",
    "绝对",
    "配对",
    "核对",
    "不用",
    "有用",
    "没用",
    "使用",
    "采用",
    "调用",
    "启用",
    "禁用",
    "应用",
    "复用",
    "通用",
    "专用",
    "作用",
    "费用",
    "信用",
    "还在",
    "不在",
    "存在",
    "实在",
    "健在",
    "内在",
    "潜在",
)
_DANGLING_DEMONSTRATIVES = frozenset(
    {"这个", "那个", "这", "那", "这些", "那些", "这里", "那里", "这边", "那边"}
)
_ENUMERATOR_OPENER = re.compile(r"^(?:嗯|啊|那|诶|好)?[,，、\s]*(?:首先|第一(?:点|个)?|一方面)")
_ENUMERATOR_CONTINUATION = re.compile(r"(?:其次|第二|然后|再一个|另外|还有|另一方面|最后)")
_CONDITIONAL_OPENER = re.compile(
    r"^(?:因为|由于|虽然|尽管|如果|假如|要是|只要|只有|除非|无论|不管|既然|哪怕|即使)"
)
_TOPIC_DE_PHRASE = re.compile(r"^[\u4e00-\u9fff]{1,4}的[\u4e00-\u9fff]{1,4}$")
_TOPIC_PREDICATE_HINT = re.compile(
    r"[吗呢吧呀么啥谁哪几怎跑看改查停换切合推删加开关试修建发写做是没不有能会要]"
)
_EN_DANGLING_TAIL = re.compile(
    r"\b(?:and|or|but|because|so|if|when|while|though|with|without|for|to|from|in|on|at|by"
    r"|about|into|like|that|which|who|the|a|an|my|your|our|is|are|was|were|have|has"
    r"|can|could|will|would|should|want to|going to|how to|what about)$",
    re.I,
)
_SEAMLESS_GLUE_TAIL = re.compile(
    r"(?:对于|关于|至于|按照|根据|通过|因为|由于|如果|假如|要是|虽然|尽管"
    r"|就是|而是|都是|也是|只是|想要|打算|准备|需要|应该"
    r"|[和跟与同对把被给让用按向往从在比的是])$"
)


def is_incomplete_utterance(text: str) -> bool:
    """Heuristic 0 ms check for mid-breath / mid-thought utterances that deserve extra hold."""
    raw = str(text).strip()
    if not raw:
        return False
    if _OPEN_PUNCT_TAIL.search(raw):
        return True
    ended_with_q_or_bang = bool(re.search(r"[！？!?]\s*$", raw))
    stripped = re.sub(r"[。．.！？!?…—\s]+$", "", raw).strip()
    if not stripped:
        return False
    clauses = [c.strip() for c in re.split(r"[。．.！？!?；;，,、]+", stripped) if c.strip()]
    if not clauses:
        return False
    last = clauses[-1]
    compact = re.sub(r"\s+", "", stripped)

    if len(compact) >= 3 and _MULTI_CHAR_DANGLING_TAIL.search(last):
        return True
    if _SINGLE_CHAR_DANGLING_TAIL.search(last) and not last.endswith(_COMPLETE_DISYLLABIC_TAILS):
        return True
    if last in _DANGLING_DEMONSTRATIVES and (len(clauses) >= 2 or not ended_with_q_or_bang):
        return True
    if _ENUMERATOR_OPENER.search(stripped) and not _ENUMERATOR_CONTINUATION.search(stripped):
        return True
    if len(clauses) == 1 and not ended_with_q_or_bang and _CONDITIONAL_OPENER.search(last):
        return True
    if (
        len(clauses) == 1
        and not ended_with_q_or_bang
        and _TOPIC_DE_PHRASE.fullmatch(compact)
        and not compact.endswith(_COMPLETE_DISYLLABIC_TAILS)
        and not _TOPIC_PREDICATE_HINT.search(compact)
    ):
        return True
    if not ended_with_q_or_bang and _EN_DANGLING_TAIL.search(stripped):
        return True
    return False


def join_spoken_clauses(parts: list[str]) -> str:
    """Merge breath-separated ASR segments without leaving bogus mid-sentence periods."""
    cleaned_parts = [str(p).strip() for p in parts if str(p).strip()]
    if not cleaned_parts:
        return ""
    merged = cleaned_parts[0]
    for nxt in cleaned_parts[1:]:
        nxt_clean = re.sub(r"^[,，、\s]+", "", nxt)
        if not nxt_clean:
            continue
        if re.search(r"[！？!?]\s*$", merged):
            sep = " " if merged[-1].isascii() and nxt_clean[0].isascii() else ""
            merged = f"{merged.rstrip()}{sep}{nxt_clean}"
            continue
        stem = re.sub(r"[。．.，,、；;：:\s]+$", "", merged)
        if not stem:
            merged = nxt_clean
            continue
        if stem[-1].isascii() or nxt_clean[0].isascii():
            merged = f"{stem} {nxt_clean}"
        elif _SEAMLESS_GLUE_TAIL.search(stem) and not stem.endswith(_COMPLETE_DISYLLABIC_TAILS):
            merged = f"{stem}{nxt_clean}"
        else:
            merged = f"{stem}，{nxt_clean}"
    return merged


def _parse_classifier_label(raw: str) -> IntentAction:
    match = re.search(r"\b(INTERRUPT|SEND|STOP|IGNORE|CONFIRM)\b", raw.upper())
    if not match:
        return "confirm"
    token = match.group(1)
    if token in ("INTERRUPT", "SEND"):
        return "send"
    if token == "STOP":
        return "stop"
    if token == "IGNORE":
        return "ignore"
    return "confirm"


async def _request_barge_in_label(
    endpoint: LLMEndpoint,
    user_prompt: str,
    *,
    http: httpx.AsyncClient,
    timeout: float,
    disable_thinking: bool,
) -> tuple[int, str]:
    base = endpoint.base_url.rstrip("/")
    if endpoint.protocol == "openai":
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        headers: Dict[str, str] = {"content-type": "application/json"}
        if endpoint.api_key:
            headers["authorization"] = f"Bearer {endpoint.api_key}"
        body: Dict[str, object] = {
            "model": endpoint.model,
            "max_tokens": 16,
            "temperature": 0,
            "stream": True,
            "messages": [
                {"role": "system", "content": BARGE_IN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        if disable_thinking:
            body["reasoning_effort"] = "none"
    else:
        url = f"{base}/v1/messages"
        headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        if endpoint.bearer:
            headers["authorization"] = f"Bearer {endpoint.api_key}"
        else:
            headers["x-api-key"] = endpoint.api_key
        body = {
            "model": endpoint.model,
            "max_tokens": 16,
            "stream": True,
            "system": BARGE_IN_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if disable_thinking:
            body["thinking"] = {"type": "disabled"}
            if _openai_supports_reasoning_effort(endpoint.model):
                body["reasoning_effort"] = "none"

    req_timeout = httpx.Timeout(timeout, connect=min(timeout, 2.0))
    async with http.stream("POST", url, headers=headers, json=body, timeout=req_timeout) as resp:
        if resp.status_code >= 400:
            await resp.aread()
            return resp.status_code, ""
        content_type = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" not in content_type:
            raw_bytes = await resp.aread()
            text_body = raw_bytes.decode("utf-8", "replace")
            if "data:" in text_body:
                collected_lines: list[str] = []
                for line in text_body.splitlines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        item = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    if endpoint.protocol == "openai":
                        for choice in item.get("choices") or []:
                            delta_text = (choice.get("delta") or {}).get("content")
                            if isinstance(delta_text, str) and delta_text:
                                collected_lines.append(delta_text)
                    elif item.get("type") == "content_block_delta":
                        delta = item.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            collected_lines.append(str(delta["text"]))
                return 200, "".join(collected_lines)
            try:
                payload = json.loads(text_body)
            except json.JSONDecodeError:
                return 200, text_body
            if endpoint.protocol == "openai":
                choices = payload.get("choices") or []
                msg = (choices[0].get("message") or {}) if choices else {}
                return 200, str(msg.get("content") or "")
            blocks = payload.get("content") or []
            parts = [
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            return 200, "".join(parts)
        collected: list[str] = []
        async for item in _sse_data(resp):
            if endpoint.protocol == "openai":
                for choice in item.get("choices") or []:
                    delta_text = (choice.get("delta") or {}).get("content")
                    if isinstance(delta_text, str) and delta_text:
                        collected.append(delta_text)
            elif item.get("type") == "content_block_delta":
                delta = item.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    collected.append(str(delta["text"]))
            joined = "".join(collected)
            if re.search(r"\b(INTERRUPT|SEND|STOP|IGNORE|CONFIRM)\b", joined.upper()):
                return 200, joined
        return 200, "".join(collected)


async def classify_barge_in(
    utterance: str,
    spoken_text: str,
    endpoint: LLMEndpoint,
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = 1.6,
    _thinking_state: Optional[list[bool]] = None,
) -> IntentAction:
    """Classify an ambiguous overlapping utterance within a strict latency budget."""
    cleaned = utterance.strip()
    if not cleaned:
        return "ignore"
    recent_spoken = (spoken_text or "").strip()[-240:]
    user_prompt = (
        f"Assistant speaking: {recent_spoken or '(assistant speaking)'}\n"
        f"Microphone speech: {cleaned}"
    )
    owned = client is None
    http: Optional[httpx.AsyncClient] = client

    async def _attempt() -> IntentAction:
        assert http is not None
        use_disable_thinking = True if _thinking_state is None else _thinking_state[0]
        status, raw = await _request_barge_in_label(
            endpoint,
            user_prompt,
            http=http,
            timeout=timeout,
            disable_thinking=use_disable_thinking,
        )
        if status == 400 and use_disable_thinking:
            if _thinking_state is not None:
                _thinking_state[0] = False
            status, raw = await _request_barge_in_label(
                endpoint,
                user_prompt,
                http=http,
                timeout=timeout,
                disable_thinking=False,
            )
        if status >= 400 or not raw:
            return "confirm"
        return _parse_classifier_label(raw)

    try:
        if http is None:
            http = create_async_client(
                endpoint.base_url,
                timeout=httpx.Timeout(timeout, connect=min(timeout, 2.0)),
            )
        return await asyncio.wait_for(_attempt(), timeout=timeout)
    except asyncio.CancelledError:
        raise
    except (TimeoutError, httpx.HTTPError, VoiceLLMError, Exception):
        return "confirm"
    finally:
        if owned and http is not None:
            await http.aclose()


def make_llm_barge_in_classifier(
    endpoint: LLMEndpoint,
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = 1.6,
) -> BargeInClassifier:
    thinking_state = [True]

    async def _classify(utterance: str, spoken_text: str) -> Optional[IntentAction]:
        return await classify_barge_in(
            utterance,
            spoken_text,
            endpoint,
            client=client,
            timeout=timeout,
            _thinking_state=thinking_state,
        )

    return _classify
