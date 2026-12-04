"""Turn agent Markdown into text that sounds natural when synthesized.

The Chat keeps the full answer; speech only needs what a listener can follow.
Code, tables, URLs, hashes and long paths are summarized instead of being
spelled out, and list items become separate sentences.
"""

from __future__ import annotations

import re

_CJK = re.compile(r"[一-鿿]")
_SPEAKABLE = re.compile(r"[^\W_]")
_GOAL_BLOCK = re.compile(
    r"<goal-(checkpoint|status|plan)\b[^>]*>[\s\S]*?</goal-\1>",
    re.IGNORECASE,
)
_GOAL_UNCLOSED = re.compile(
    r"<goal-(?:checkpoint|status|plan)(?:\s[^>]*|>(?!`)|$)[\s\S]*$",
    re.IGNORECASE,
)
_GOAL_PARTIAL_TAIL = re.compile(r"<(?:g(?:o(?:a(?:l(?:-[a-z]*)?)?)?)?)?$", re.IGNORECASE)
_GOAL_OPEN = re.compile(r"<goal-(checkpoint|status|plan)(?=[\s>])", re.IGNORECASE)
_GOAL_OPEN_PREFIXES = ("<goal-checkpoint", "<goal-status", "<goal-plan")
_FENCE_OPEN = re.compile(r"`{3,}|~{3,}")
_FENCE = re.compile(r"(?:```|~~~)[\s\S]*?(?:```|~~~|$)")
_TABLE_DELIM = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_INLINE_PIPE_ALT = re.compile(r"^\|[A-Za-z0-9_+-]+(?:\|[A-Za-z0-9_+-]+)+\|$")
_NARRATE_IMMEDIATE_END = re.compile(r"[。！？!?；;\n]")
_NARRATE_PUNCT_SPACE = re.compile(r"[.:](?=\s)")
_NARRATE_LIST_PREFIX = re.compile(r"^\s*\d+\.$")
_NARRATE_SOFT_BREAK = re.compile(r"[，、：]|,(?!\d)|:(?=\s)")
_HR = re.compile(r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})\s*$")
_LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()\s]|\([^()\s]*\))+\)")
_URL = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_API_ROUTE = re.compile(
    r"(?P<verb>\b(?:GET|POST|PUT|PATCH|DELETE)\s+)(?P<route>/(?:[\w.{}:-]+/)*[\w.{}:-]+)"
    r"|(?<![\w.])(?P<bare>/(?:v\d+|api)(?:/[\w.{}:-]+)+)"
)
_PATH = re.compile(
    r"(?<![\w.])(?:"
    r"(?:~|\.{1,2})(?:/[\w.@+-]+)+/?"
    r"|(?:/[\w.@+-]+){2,}/?"
    r"|[\w.@+-]+(?:/[\w.@+-]+){2,}/?"
    r"|[\w.@+-]+(?:/[\w.@+-]+)+\.\w{1,6}"
    r")(?::\d+(?::\d+|-\d+)?)?"
)
_FILE_LINE = re.compile(r"\b([\w.-]+\.\w{1,6}):\d+(?::\d+|-\d+)?\b")
_COMMIT_HASH = re.compile(
    r"(?:(?P<art>\b(?:a|the|this)\s+))?"
    r"(?P<already>已)?(?P<kw>提交(?:号|记录)?|\b(?:commit|sha)\b)\s*[:：]?\s*"
    r"[0-9a-f]{7,40}\b",
    re.I,
)
_HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_LIST_ITEM = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_HEADING = re.compile(r"^\s*#{1,6}\s*")
_QUOTE = re.compile(r"^\s*>\s?")
# Underscore emphasis only at word edges, so snake_case identifiers survive.
# Single "*" only at word edges, so arithmetic such as 3*4*5 survives.
_EMPHASIS = re.compile(
    r"(\*\*|~~)(?=\S)(.+?)(?<=\S)\1"
    r"|(?<![\w*])(\*|__|_)(?=[^\s*\d])(.+?)(?<=[^\s*\d])\3(?![\w*])"
)
_SYMBOLS_ZH = {
    "->": "到",
    "=>": "到",
    "→": "到",
    ">=": "大于等于",
    "<=": "小于等于",
    "!=": "不等于",
    "≥": "大于等于",
    "≤": "小于等于",
    "≠": "不等于",
    "×": "乘",
    "✅": "",
    "❌": "",
    "⚠️": "",
    "✓": "",
    "✗": "",
}
_SYMBOLS_EN = {
    "->": " to ",
    "=>": " to ",
    "→": " to ",
    ">=": " at least ",
    "<=": " at most ",
    "!=": " not equal to ",
    "≥": " at least ",
    "≤": " at most ",
    "≠": " not equal to ",
    "×": " times ",
    "✅": "",
    "❌": "",
    "⚠️": "",
    "✓": "",
    "✗": "",
}
_UNIT_ZH = {
    "μs": "微秒",
    "us": "微秒",
    "ms": "毫秒",
    "s": "秒",
    "sec": "秒",
    "secs": "秒",
    "min": "分钟",
    "mins": "分钟",
    "h": "小时",
    "hr": "小时",
    "hrs": "小时",
}
_UNIT_EN = {
    "μs": ("microsecond", "microseconds"),
    "us": ("microsecond", "microseconds"),
    "ms": ("millisecond", "milliseconds"),
    "s": ("second", "seconds"),
    "sec": ("second", "seconds"),
    "secs": ("second", "seconds"),
    "min": ("minute", "minutes"),
    "mins": ("minute", "minutes"),
    "h": ("hour", "hours"),
    "hr": ("hour", "hours"),
    "hrs": ("hour", "hours"),
}


def _labels(zh: bool) -> dict[str, str]:
    if zh:
        return {
            "code": "代码见聊天记录",
            "table": "表格见聊天记录",
            "link": "链接",
            "hash": "提交号",
            "id": "编号",
        }
    return {
        "code": "code is in the chat",
        "table": "table is in the chat",
        "link": "a link",
        "hash": "a commit",
        "id": "an ID",
    }


def _path_name(match: re.Match[str]) -> str:
    path = match.group(0).rstrip("/")
    path = re.sub(r":\d+(?::\d+|-\d+)?$", "", path)
    return path.rsplit("/", 1)[-1]


def _replace_url(label_link: str, match: re.Match[str]) -> str:
    raw = match.group(0)
    suffix = ""
    while raw and (
        raw[-1] in ".,;:!?"
        or (raw[-1] == ")" and raw.count(")") > raw.count("("))
        or (raw[-1] == "]" and raw.count("]") > raw.count("["))
    ):
        suffix = raw[-1] + suffix
        raw = raw[:-1]
    return label_link + suffix


def _replace_commit(match: re.Match[str]) -> str:
    art = match.group("art") or ""
    already = match.group("already") or ""
    kw = match.group("kw")
    if _CJK.search(kw):
        return "已提交" if already else "该提交"
    if art:
        return f"{art}commit"
    return "The commit" if kw[0].isupper() else "the commit"


def _normalize_units_and_flags(text: str, *, zh: bool) -> str:
    # Strip underscores inside numbers (100_000 -> 100000) before snake_case splitting.
    text = re.sub(r"(?<=\d)_(?=\d)", "", text)
    # Percentages
    text = re.sub(
        r"(\d+(?:\.\d+)?)\s*%",
        (lambda m: f"百分之{m.group(1)}") if zh else (lambda m: f"{m.group(1)} percent"),
        text,
    )
    # Numeric dash/wave ranges (1.2–1.8 -> 1.2 to 1.8)
    text = re.sub(r"(?<=\d)\s*[–—~～]\s*(?=\d)", "到" if zh else " to ", text)
    # Compound durations (e.g. 2m30s, 1h20m)
    text = re.sub(
        r"(?<!\w)(\d+)\s*h\s*(\d+)\s*m(?:in)?\b",
        (
            (lambda m: f"{m.group(1)}小时{m.group(2)}分")
            if zh
            else (lambda m: f"{m.group(1)} hours {m.group(2)} minutes")
        ),
        text,
    )
    text = re.sub(
        r"(?<!\w)(\d+)\s*m\s*(\d+(?:\.\d+)?)\s*s\b",
        (
            (lambda m: f"{m.group(1)}分{m.group(2)}秒")
            if zh
            else (lambda m: f"{m.group(1)} minutes {m.group(2)} seconds")
        ),
        text,
    )

    def _unit_sub(m: re.Match[str]) -> str:
        num, unit = m.group(1), m.group(2)
        key = unit if unit == "μs" else unit.lower()
        if zh:
            return f"{num}{_UNIT_ZH[key]}"
        singular, plural = _UNIT_EN[key]
        word = singular if num in {"1", "1.0"} else plural
        return f"{num} {word}"

    text = re.sub(
        r"(?<!\w)(?!(?:19|20)\d{2}s\b)(\d+(?:\.\d+)?)\s*(μs|us|ms|secs?|mins?|hrs?|s|h)\b",
        _unit_sub,
        text,
    )
    # Versions: avoid redundant "版本 v2.1" -> "版本 2.1", and read standalone v2.10.0-rc1 naturally.
    text = re.sub(r"(版本\s*)[vV](?=\d+\.\d+)", r"\1", text)
    text = re.sub(r"(\bversion\s+)[vV](?=\d+\.\d+)", r"\1", text, flags=re.I)

    def _ver_sub(m: re.Match[str]) -> str:
        ver = m.group(1).replace("-", " ")
        return f"版本 {ver}" if zh else f"version {ver}"

    text = re.sub(r"\b[vV](\d+\.\d+(?:\.\d+)*(?:-[A-Za-z0-9.]+)?)\b", _ver_sub, text)
    # CLI flags: --max-tokens=800 -> max tokens 800; standalone -n -> dash n / 杠 n
    text = re.sub(
        r"(?<!\w)--([A-Za-z0-9][A-Za-z0-9-]*)(?:=([^\s,;)]+))?",
        lambda m: (m.group(1).replace("-", " ") + (f" {m.group(2)}" if m.group(2) else "")),
        text,
    )
    text = re.sub(
        r"(?:(?<=^)|(?<=\s))-([A-Za-z])\b",
        (lambda m: f"杠 {m.group(1)}") if zh else (lambda m: f"dash {m.group(1)}"),
        text,
    )
    return text


def _strip_goal_blocks(text: str) -> str:
    text = _GOAL_BLOCK.sub("", text)
    text = _GOAL_UNCLOSED.sub("", text)
    text = re.sub(
        r"`<goal-(checkpoint|status|plan)>`",
        lambda m: f"goal {m.group(1)}",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<g(?:o(?:a(?:l(?:-[a-z-]*)?)?)?)?$", "", text, flags=re.IGNORECASE)
    return text


def speakable(text: str, *, terminate: bool = True) -> str:
    """Return a listener-friendly version of an agent answer.

    ``terminate`` ends each block with sentence punctuation; streamed fragments
    that are already split into sentences keep their own punctuation.
    """
    text = _strip_goal_blocks(text)
    zh = bool(_CJK.search(text))
    label = _labels(zh)
    code_note = f"（{label['code']}）" if zh else f"({label['code']})"
    table_note = f"（{label['table']}）" if zh else f"({label['table']})"
    text = _FENCE.sub(f"\n{code_note}\n", text)
    raw_lines = text.splitlines()
    lines = []
    in_table = False
    for idx, line in enumerate(raw_lines):
        unquoted = _INLINE_CODE.sub("", line)
        if in_table:
            if "|" in unquoted or _TABLE_DELIM.match(line):
                continue
            in_table = False
        has_delim_next = idx + 1 < len(raw_lines) and bool(_TABLE_DELIM.match(raw_lines[idx + 1]))
        if ("|" in unquoted and has_delim_next) or _TABLE_DELIM.match(line):
            note = table_note + (("。" if zh else ".") if terminate else "")
            lines.append(note)
            in_table = True
            continue
        if _HR.match(line):
            continue
        line = _HEADING.sub("", line)
        line = _QUOTE.sub("", line)
        line = _LIST_ITEM.sub("", line)
        line = line.strip()
        if line:
            # Each block or list item is its own spoken sentence.
            if terminate and not re.search(r"[。！？!?.;；:：，,、]$", line):
                line += "。" if (_CJK.search(line) or zh) else "."
            lines.append(line)
    text = " ".join(lines)
    text = _LINK.sub(lambda m: m.group(1).strip() or label["link"], text)
    text = _URL.sub(lambda m: _replace_url(label["link"], m), text)
    text = _UUID.sub(label["id"], text)
    text = _INLINE_CODE.sub(lambda m: m.group(1), text)
    text = _API_ROUTE.sub(
        lambda m: (
            (m.group("verb") or "")
            + re.sub(r"[/{}]+", " ", m.group("route") or m.group("bare") or "").strip()
        ),
        text,
    )
    text = _PATH.sub(_path_name, text)
    text = _FILE_LINE.sub(lambda m: m.group(1), text)
    text = _COMMIT_HASH.sub(_replace_commit, text)
    text = _HASH.sub(label["hash"], text)
    text = _EMPHASIS.sub(lambda m: m.group(2) or m.group(4), text)
    for symbol, word in (_SYMBOLS_ZH if zh else _SYMBOLS_EN).items():
        text = text.replace(symbol, word)
    text = re.sub(r"\s+>\s+", " 大于 " if zh else " greater than ", text)
    text = re.sub(r"\s+<\s+", " 小于 " if zh else " less than ", text)
    text = _normalize_units_and_flags(text, zh=zh)
    # Non-table pipe alternations and shell pipes
    or_sep = " 或 " if zh else " or "
    text = re.sub(
        r"\|([A-Za-z0-9_+-]+(?:\|[A-Za-z0-9_+-]+)+)\|",
        lambda m: or_sep.join(m.group(1).split("|")),
        text,
    )
    text = re.sub(r"\|\|", or_sep, text)
    text = re.sub(r"(?<=[A-Za-z0-9_+-])\|(?=[A-Za-z0-9_+-])", or_sep, text)
    text = re.sub(r"\s+\|\s+", "，" if zh else ", ", text)
    text = re.sub(r"(?<=\w)_(?=\w)", " ", text)  # snake_case reads as words
    text = re.sub(r"(?<=\d)\*(?=\d)", " x " if not zh else "乘", text)
    text = re.sub(r"[*_`#>|~\"]+", "", text)
    text = re.sub(r"\s+([，。！？、；：.,;!?])", r"\1", text)
    text = re.sub(r"([:：])\s*[。.]+", r"\1", text)
    text = re.sub(r"([。！？.])\s*[。.]+", r"\1", text)
    return " ".join(text.split()).strip()


def _partial_goal_suffix(text: str) -> int:
    lowered = text.lower()
    best = 0
    for prefix in _GOAL_OPEN_PREFIXES:
        max_len = min(len(lowered), len(prefix))
        for length in range(1, max_len + 1):
            if lowered.endswith(prefix[:length]):
                best = max(best, length)
    return best


def _partial_fence_suffix(text: str) -> int:
    for ch in ("`", "~"):
        if text.endswith(ch):
            count = len(text) - len(text.rstrip(ch))
            return count
    return 0


def _is_confirmed_table_prefix(stripped: str) -> bool:
    if _TABLE_DELIM.match(stripped):
        return True
    if not stripped.startswith("|") or "|" not in stripped[1:]:
        return False
    if _INLINE_PIPE_ALT.match(stripped.strip()):
        return False
    return " " in stripped or "\t" in stripped or stripped.count("|") >= 3


def _is_table_line(line: str, rest: str) -> bool:
    if _TABLE_DELIM.match(line):
        return True
    stripped = line.strip()
    if not stripped.startswith("|") or "|" not in stripped[1:]:
        return False
    if _INLINE_PIPE_ALT.match(stripped):
        first_rest = rest.split("\n", 1)[0] if rest else ""
        return bool(first_rest and _TABLE_DELIM.match(first_rest))
    return True


def _next_sentence_end(prose: str) -> int:
    best = -1
    imm = _NARRATE_IMMEDIATE_END.search(prose)
    if imm is not None:
        # Don't split inside an unclosed inline code span unless at a newline.
        if prose[imm.start()] == "\n" or prose[: imm.end()].count("`") % 2 == 0:
            best = imm.end()
    for match in _NARRATE_PUNCT_SPACE.finditer(prose):
        end = match.end()
        if best >= 0 and end >= best:
            break
        if _NARRATE_LIST_PREFIX.match(prose[:end]):
            continue
        if prose[:end].count("`") % 2 == 1:
            continue
        best = end
        break
    return best


class DirectStreamNarrator:
    """Incrementally split streamed agent Markdown into speakable clauses.

    Strips Hub Goal protocol blocks (``<goal-checkpoint>``, ``<goal-status>``,
    ``<goal-plan>``), summarizes fenced code blocks and Markdown tables once
    per block, and splits prose on sentence and soft clause boundaries.
    """

    def __init__(self, soft_limit: int = 56, *, first_limit: int = 20) -> None:
        self.soft_limit = soft_limit
        self.first_limit = first_limit
        self._raw_pending = ""
        self._in_goal: str | None = None
        self._in_fence: str | None = None
        self._in_table = False
        self._at_line_start = True
        self._line_hold = ""
        self._prose = ""
        self._emitted = False
        self._zh = False
        self._last_placeholder: str | None = None

    def reset(self) -> None:
        self._raw_pending = ""
        self._in_goal = None
        self._in_fence = None
        self._in_table = False
        self._at_line_start = True
        self._line_hold = ""
        self._prose = ""
        self._emitted = False
        self._zh = False
        self._last_placeholder = None

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._raw_pending += delta
        out: list[str] = []
        self._consume_raw(out, final=False)
        return out

    def finish(self) -> list[str]:
        out: list[str] = []
        self._consume_raw(out, final=True)
        return out

    def _code_note(self) -> str:
        label = _labels(self._zh)["code"]
        return f"（{label}）。" if self._zh else f"({label})."

    def _table_note(self) -> str:
        label = _labels(self._zh)["table"]
        return f"（{label}）。" if self._zh else f"({label})."

    def _emit_placeholder(self, kind: str, out: list[str]) -> None:
        if self._last_placeholder == kind:
            return
        out.append(self._code_note() if kind == "code" else self._table_note())
        self._emitted = True
        self._last_placeholder = kind

    def _flush_prose(self, out: list[str]) -> None:
        if self._line_hold and not self._in_table:
            self._prose += self._line_hold
            self._line_hold = ""
        if self._prose.strip():
            raw = self._prose
            self._prose = ""
            self._emit_clause(raw, out)
        else:
            self._prose = ""

    def _enter_table(self, out: list[str]) -> None:
        self._flush_prose(out)
        self._emit_placeholder("table", out)
        self._in_table = True

    def _emit_clause(self, raw_clause: str, out: list[str]) -> None:
        cleaned = speakable(raw_clause, terminate=True)
        if cleaned and _SPEAKABLE.search(cleaned):
            if _CJK.search(cleaned):
                self._zh = True
            out.append(cleaned)
            self._emitted = True
            self._last_placeholder = None

    def _consume_raw(self, out: list[str], *, final: bool) -> None:
        while self._raw_pending:
            if self._in_goal is not None:
                closer = f"</goal-{self._in_goal}>"
                idx = self._raw_pending.lower().find(closer)
                if idx >= 0:
                    self._raw_pending = self._raw_pending[idx + len(closer) :]
                    self._in_goal = None
                    continue
                if final:
                    self._raw_pending = ""
                    self._in_goal = None
                else:
                    keep = min(len(self._raw_pending), len(closer) - 1)
                    self._raw_pending = self._raw_pending[-keep:] if keep else ""
                break

            if self._in_fence is not None:
                idx = self._raw_pending.find(self._in_fence)
                if idx >= 0:
                    end = idx + len(self._in_fence)
                    fence_ch = self._in_fence[0]
                    if end == len(self._raw_pending) and not final:
                        self._raw_pending = self._raw_pending[idx:]
                        break
                    while end < len(self._raw_pending) and self._raw_pending[end] == fence_ch:
                        end += 1
                    if end < len(self._raw_pending) and self._raw_pending[end] == "\n":
                        end += 1
                    self._raw_pending = self._raw_pending[end:]
                    self._in_fence = None
                    self._at_line_start = True
                    continue
                if final:
                    self._raw_pending = ""
                    self._in_fence = None
                else:
                    keep = min(len(self._raw_pending), len(self._in_fence) - 1)
                    self._raw_pending = self._raw_pending[-keep:] if keep else ""
                break

            goal_match = _GOAL_OPEN.search(self._raw_pending)
            fence_match = _FENCE_OPEN.search(self._raw_pending)
            # If a fence opener sits right at the tail, wait one delta in case of 4+ backticks.
            if (
                fence_match is not None
                and fence_match.end() == len(self._raw_pending)
                and not final
                and (goal_match is None or fence_match.start() < goal_match.start())
            ):
                if fence_match.start() > 0:
                    self._accept_visible(self._raw_pending[: fence_match.start()], out, final=False)
                    self._raw_pending = self._raw_pending[fence_match.start() :]
                break

            first_kind: str | None = None
            if goal_match is not None and (
                fence_match is None or goal_match.start() <= fence_match.start()
            ):
                first_kind = "goal"
            elif fence_match is not None:
                first_kind = "fence"

            if first_kind == "goal":
                assert goal_match is not None
                before = self._raw_pending[: goal_match.start()]
                preceded_by_tick = (before.endswith("`")) or (
                    not before and (self._line_hold or self._prose).endswith("`")
                )
                if preceded_by_tick:
                    tail = self._raw_pending[goal_match.start() :]
                    gt = tail.find(">")
                    if gt < 0 and not final and len(tail) < 64:
                        if before:
                            self._accept_visible(before, out, final=False)
                            self._raw_pending = tail
                        break
                    if gt >= 0:
                        if gt + 1 == len(tail) and not final:
                            if before:
                                self._accept_visible(before, out, final=False)
                                self._raw_pending = tail
                            break
                        if gt + 1 < len(tail) and tail[gt + 1] == "`":
                            # Inline code mention like `<goal-checkpoint>`: keep prose.
                            self._accept_visible(
                                self._raw_pending[: goal_match.start() + gt + 2], out, final=False
                            )
                            self._raw_pending = self._raw_pending[goal_match.start() + gt + 2 :]
                            continue
                if before:
                    self._accept_visible(before, out, final=False)
                self._flush_prose(out)
                self._in_goal = goal_match.group(1).lower()
                self._raw_pending = self._raw_pending[goal_match.end() :]
                continue

            if first_kind == "fence":
                assert fence_match is not None
                before = self._raw_pending[: fence_match.start()]
                if before:
                    self._accept_visible(before, out, final=False)
                if _CJK.search(self._prose) or _CJK.search(self._line_hold):
                    self._zh = True
                self._flush_prose(out)
                self._emit_placeholder("code", out)
                self._in_fence = fence_match.group(0)
                self._raw_pending = self._raw_pending[fence_match.end() :]
                continue

            if final:
                cleaned_tail = re.sub(
                    r"<g(?:o(?:a(?:l(?:-[a-z-]*)?)?)?)?$",
                    "",
                    self._raw_pending,
                    flags=re.IGNORECASE,
                )
                self._raw_pending = ""
                if cleaned_tail:
                    self._accept_visible(cleaned_tail, out, final=False)
                break

            hold = max(
                _partial_goal_suffix(self._raw_pending),
                _partial_fence_suffix(self._raw_pending),
            )
            emit_end = len(self._raw_pending) - hold
            if emit_end > 0:
                self._accept_visible(self._raw_pending[:emit_end], out, final=False)
                self._raw_pending = self._raw_pending[emit_end:]
            break

        if final:
            self._accept_visible("", out, final=True)

    def _accept_visible(self, text: str, out: list[str], *, final: bool) -> None:
        if _CJK.search(text):
            self._zh = True
        buf = self._line_hold + text
        self._line_hold = ""
        while buf:
            if self._in_table:
                nl = buf.find("\n")
                if nl < 0 and not final:
                    if len(buf) > 512 and "|" in _INLINE_CODE.sub("", buf):
                        buf = "|"
                    self._line_hold = buf
                    return
                line = buf if nl < 0 else buf[:nl]
                rest = "" if nl < 0 else buf[nl + 1 :]
                unquoted = _INLINE_CODE.sub("", line)
                if "|" in unquoted or _TABLE_DELIM.match(line):
                    buf = rest
                    self._at_line_start = nl >= 0
                    continue
                self._in_table = False
                self._at_line_start = True
                continue

            if self._at_line_start:
                stripped = buf.lstrip(" \t")
                if not stripped:
                    if not final and len(buf) <= 16:
                        self._line_hold = buf
                        return
                    self._prose += buf
                    self._at_line_start = False
                    buf = ""
                    break
                if stripped.startswith("|"):
                    nl = buf.find("\n")
                    if nl < 0 and not final:
                        if _is_confirmed_table_prefix(stripped):
                            self._enter_table(out)
                            self._line_hold = "|"
                            return
                        self._line_hold = buf
                        return
                    line = buf if nl < 0 else buf[:nl]
                    rest = "" if nl < 0 else buf[nl + 1 :]
                    if _is_table_line(line, rest):
                        self._enter_table(out)
                        buf = rest
                        self._at_line_start = nl >= 0
                        continue
                    self._prose += line + ("\n" if nl >= 0 else "")
                    self._at_line_start = nl >= 0
                    buf = rest
                    self._drain_prose(out, final=False)
                    continue

            nl = buf.find("\n")
            if nl < 0:
                self._prose += buf
                self._at_line_start = False
                buf = ""
            else:
                line = buf[:nl]
                rest = buf[nl + 1 :]
                first_rest = rest.split("\n", 1)[0] if rest else ""
                if (
                    first_rest
                    and "|" in _INLINE_CODE.sub("", line)
                    and _TABLE_DELIM.match(first_rest)
                ):
                    self._enter_table(out)
                    buf = rest
                    self._at_line_start = True
                    continue
                self._prose += line + "\n"
                self._at_line_start = True
                buf = rest
            self._drain_prose(out, final=False)

        if final:
            self._in_table = False
            self._drain_prose(out, final=True)

    def _drain_prose(self, out: list[str], *, final: bool) -> None:
        while True:
            end = _next_sentence_end(self._prose)
            if end < 0:
                break
            clause = self._prose[:end]
            self._prose = self._prose[end:].lstrip(" \t")
            if clause.strip():
                self._emit_clause(clause, out)

        while len(self._prose) > (self.soft_limit if self._emitted else self.first_limit):
            limit = self.soft_limit if self._emitted else self.first_limit
            minimum = 8 if not self._emitted else 12
            candidates = [
                m.end()
                for m in _NARRATE_SOFT_BREAK.finditer(self._prose, 0, self.soft_limit * 2)
                if m.end() >= minimum
                and (
                    len(self._prose) > limit * 2
                    or (
                        self._prose[: m.end()].count("`") % 2 == 0
                        and self._prose[: m.end()].count("[") <= self._prose[: m.end()].count("]")
                    )
                )
            ]
            within = [pos for pos in candidates if pos <= limit]
            after = [pos for pos in candidates if pos > limit]
            if within or after:
                cut = within[-1] if within else after[0]
                clause = self._prose[:cut]
                self._prose = self._prose[cut:].lstrip(" \t")
                self._emit_clause(clause, out)
                continue
            if len(self._prose) >= self.soft_limit * 2:
                window = self._prose[: self.soft_limit * 2]
                space = window.rfind(" ")
                cut = space + 1 if space >= self.soft_limit else self.soft_limit * 2
                clause = self._prose[:cut]
                self._prose = self._prose[cut:].lstrip(" \t")
                self._emit_clause(clause, out)
                continue
            break

        if final and self._prose.strip():
            clause = self._prose
            self._prose = ""
            self._emit_clause(clause, out)
        elif final:
            self._prose = ""
