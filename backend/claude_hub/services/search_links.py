"""Link extraction, anti-bleed local context parsing, and Tier 0/1/2 relevance ranking for Cmd+K search."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from .demand_patrol.models import MRStateSnapshot
from .mr_status_cache import mr_status_cache

_URL_PATH_CHARS = r"A-Za-z0-9\-._~:/@!$&*+;=%"
_URL_BODY_CHARS = r"A-Za-z0-9\-._~:/?#@!$&*+;=%"
_MR_URL_RE = re.compile(
    rf"(?<![A-Za-z0-9=/?&])https?://[{_URL_PATH_CHARS}]+/(?:merge_requests|pull)/\d+(?=$|[/#?]|__|[^A-Za-z0-9_-])(?:[{_URL_BODY_CHARS}]*)",
    re.IGNORECASE,
)
_ARENA_URL_RE = re.compile(
    rf"https?://[{_URL_BODY_CHARS}]*(?:arena|evals?|evaluation|insight)[{_URL_BODY_CHARS}]*",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(
    r"\[((?:[^\[\]\n]|\[[^\[\]\n]*\]){1,240})\]\((<)?(https?://[^\s<>()]+)(>)?\)"
)
_ANY_URL_RE = re.compile(rf"https?://[{_URL_BODY_CHARS}]+", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_GENERIC_PREFIX_RE = re.compile(
    r"^(?:(?:mr|pr|link|url|arena|eval|insight|check|see|ref|source|链接|地址|参考|查看|详情|评测)\s*[:：\-—]*\s*)+",
    re.IGNORECASE,
)
_GENERIC_ANCHOR_RE = re.compile(
    r"^(?:mr|pr|link|url|here|view|open|click|diff|diffs|detail|details|arena|eval|insight|"
    r"链接|查看|查看\s*mr|查看详情|详情|地址|点击查看|这里|评测|评测链接|看板|"
    r"[!#]?\d+|(?:mr|pr)\s*[!#]?\d+)$",
    re.IGNORECASE,
)
_TABLE_STATUS_CELL_RE = re.compile(
    r"^(?:open|opened|merged|closed|draft|wip|pass|passed|fail|failed|pending|done|todo|"
    r"已合入|待合入|未合入|已关闭|通过|失败|进行中|待审|✅|❌|⚠️|🔄|-+|—+|\d+)$",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,;:!?)'\"`>*~"
_LOCAL_WINDOW_RADIUS = 160
_MAX_LINKS_PER_RECORD = 256
_MAX_TIER2_PER_SOURCE = 5


@dataclass(frozen=True, slots=True)
class _ExtractedLink:
    """Pre-extracted MR or Arena/Eval link with structured identity and bounded local context."""

    link_kind: Literal["mr", "arena"]
    url: str
    canonical_url: str
    repo: str | None
    repo_full: str | None
    mr_iid: str | None
    short_ref: str | None
    link_ref: str | None
    anchor_text: str
    extracted_label: str
    local_context: str
    search_contexts: tuple[str, ...]
    direct_folded: str
    label_folded: str
    context_folded: str


@dataclass(slots=True)
class _AggregatedLink:
    link_kind: Literal["mr", "arena"]
    url: str
    canonical_url: str
    repo: str | None
    mr_iid: str | None
    link_ref: str | None
    title: str
    has_rich_title: bool
    winner_has_rich_title: bool
    context_snippet: str
    has_query_context: bool
    source_kind: str
    source_id: str
    source_title: str
    workspace_id: str | None
    workspace_name: str | None
    branch: str | None
    mr_state: str | None
    mr_ci_status: str | None
    updated_at_iso: str
    best_updated_ts: float
    latest_updated_ts: float
    match_tier: int
    match_subrank: int
    match_reason: str
    source_keys: set[tuple[str, str]]


def _clean_url(url: str) -> str:
    cleaned = url.rstrip(_TRAILING_PUNCT)
    while cleaned.endswith("__"):
        cleaned = cleaned[:-2].rstrip(_TRAILING_PUNCT)
    return cleaned


def _parse_mr_url(
    url: str,
) -> tuple[str, str | None, str | None, str | None, str | None, str | None]:
    """Return ``(canonical_url, repo_short, repo_full, mr_iid, short_ref, link_ref)``."""
    parsed = urlsplit(url)
    segments = [seg for seg in parsed.path.split("/") if seg]
    for idx, seg in enumerate(segments):
        low = seg.lower()
        if low in ("merge_requests", "pull") and idx + 1 < len(segments):
            iid = segments[idx + 1]
            if iid.isdigit():
                repo_segments = segments[:idx]
                if repo_segments and repo_segments[-1] == "-":
                    repo_segments = repo_segments[:-1]
                repo_full = "/".join(repo_segments) or None
                repo_short = (
                    "/".join(repo_segments[-2:]) if len(repo_segments) >= 2 else (repo_full or None)
                )
                sym = "!" if low == "merge_requests" else "#"
                short_ref = f"{sym}{iid}"
                link_ref = f"{repo_short} {short_ref}" if repo_short else short_ref
                canonical_path = "/" + "/".join(segments[: idx + 2])
                canonical_url = (
                    f"{parsed.scheme}://{parsed.netloc}{canonical_path}"
                    if parsed.scheme and parsed.netloc
                    else url
                )
                return canonical_url, repo_short, repo_full, iid, short_ref, link_ref
    return url, None, None, None, None, None


def _parse_arena_url(url: str) -> tuple[str, str | None]:
    """Return ``(canonical_url, link_ref)`` for Arena / Eval / Insight links."""
    canonical_url = url.rstrip("/")
    parsed = urlsplit(canonical_url)
    segments = [seg for seg in parsed.path.split("/") if seg]
    low_url = canonical_url.casefold()
    if "insight" in low_url:
        prefix = "Insight"
    elif "arena" in low_url:
        prefix = "Arena"
    else:
        prefix = "Eval"

    query_params = parse_qs(parsed.query)
    for key in ("task_id", "eval_id", "evaluation_id", "arena_id", "run_id", "job_id", "id"):
        values = query_params.get(key)
        if values and values[0].strip():
            return canonical_url, f"{prefix} #{values[0].strip()[:32]}"

    if segments:
        tail = segments[-1]
        if tail.isdigit() or (
            len(tail) <= 32
            and any(ch.isdigit() for ch in tail)
            and re.fullmatch(r"[A-Za-z0-9_-]+", tail) is not None
        ):
            return canonical_url, f"{prefix} #{tail}"
        tail_pair = "/".join(segments[-2:])
        if len(tail_pair) <= 48:
            return canonical_url, f"{prefix} · {tail_pair}"
    return canonical_url, f"{prefix} · {parsed.netloc}" if parsed.netloc else prefix


def _strip_md_inline(text: str) -> str:
    cleaned = text.replace("**", "").replace("__", "").replace("`", "")
    return " ".join(cleaned.split()).strip(" \t-|·:：—–")


def _clean_prose_text(raw: str) -> str:
    def _replace_md(match: re.Match[str]) -> str:
        label = _strip_md_inline(match.group(1))
        if not label or label.lower().startswith(("http://", "https://")):
            return " "
        return f" {label} "

    text = _MD_LINK_RE.sub(_replace_md, raw)
    text = _ANY_URL_RE.sub(" ", text)
    text = _HEADING_RE.sub("", text)
    text = _LIST_ITEM_RE.sub("", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"\s*\|\s*", " · ", text)
    text = " ".join(text.split())
    return text.strip(" \t·|")


def _is_generic_anchor(label: str, *, link_ref: str | None) -> bool:
    stripped = _strip_md_inline(label)
    if not stripped:
        return True
    low = stripped.casefold()
    if low.startswith(("http://", "https://")):
        return True
    if link_ref and low == link_ref.casefold():
        return True
    return _GENERIC_ANCHOR_RE.fullmatch(stripped) is not None


def _find_markdown_link_open(text: str, url_start: int, floor: int) -> tuple[int, str] | None:
    """Return ``(open_bracket_idx, anchor_text)`` if ``[label](url)`` immediately precedes ``url_start``."""
    prefix_end = url_start
    if prefix_end > floor and text[prefix_end - 1] == "<":
        prefix_end -= 1
    if prefix_end - 2 < floor or text[prefix_end - 2 : prefix_end] != "](":
        return None
    close_bracket = prefix_end - 2
    search_floor = max(floor, close_bracket - 240)
    line_floor = text.rfind("\n", search_floor, close_bracket)
    if line_floor != -1:
        search_floor = line_floor + 1

    depth = 1
    idx = close_bracket - 1
    while idx >= search_floor:
        ch = text[idx]
        if ch == "]":
            depth += 1
        elif ch == "[":
            depth -= 1
            if depth == 0:
                return idx, _strip_md_inline(text[idx + 1 : close_bracket])
        idx -= 1
    return None


def _extract_markdown_anchor(text: str, url_start: int, floor: int) -> str:
    """Extract Markdown ``[label](url)`` anchor text immediately preceding ``url_start``."""
    found = _find_markdown_link_open(text, url_start, floor)
    return found[1] if found is not None else ""


def _bounded_local_window(
    text: str,
    url_start: int,
    url_end: int,
    *,
    prev_url_end: int,
    next_url_start: int,
) -> tuple[int, int, int, int, bool]:
    """Compute anti-bleed ``(ctx_start, ctx_end, line_start, line_end, is_table_row)``."""
    text_len = len(text)
    line_start = text.rfind("\n", 0, url_start) + 1
    raw_line_end = text.find("\n", url_end)
    line_end = text_len if raw_line_end == -1 else raw_line_end
    line_text = text[line_start:line_end]
    stripped_line = line_text.strip()
    is_table_row = (stripped_line.startswith("|") and line_text.count("|") >= 2) or (
        line_text.count("|") >= 3
    )
    is_list_item = bool(_LIST_ITEM_RE.match(line_text))

    min_start = max(0, url_start - _LOCAL_WINDOW_RADIUS)
    max_end = min(text_len, url_end + _LOCAL_WINDOW_RADIUS)

    # Never cross into another URL's line or inline clause/cell.
    if prev_url_end > min_start:
        nl_after_prev = text.find("\n", prev_url_end, url_start)
        if nl_after_prev != -1:
            min_start = max(min_start, nl_after_prev + 1)
        else:
            min_start = max(min_start, prev_url_end)
            while min_start < url_start and text[min_start] in " )]>.,;、|":
                min_start += 1
            # Clamp past the last strong clause delimiter between previous URL and this URL.
            # In a Markdown table row, line 336 already advanced past prev_url's closing `|`, so
            # keeping the cell immediately preceding this URL preserves "| Label | url |".
            own_anchor = _find_markdown_link_open(text, url_start, min_start)
            anchor_or_url_start = own_anchor[0] if own_anchor is not None else url_start
            between_prev = text[min_start:anchor_or_url_start]
            clause_seps = (";", "；") if is_table_row else ("|", ";", "；")
            strong_seps = [pos for sep in clause_seps if (pos := between_prev.rfind(sep)) != -1]
            if strong_seps:
                min_start += max(strong_seps) + 1
            elif own_anchor is not None:
                comma_seps = [
                    pos for sep in (",", "，", "、") if (pos := between_prev.rfind(sep)) != -1
                ]
                if comma_seps:
                    min_start += max(comma_seps) + 1
            while min_start < anchor_or_url_start and text[min_start] in " \t":
                min_start += 1

    if next_url_start < max_end:
        nl_before_next = text.rfind("\n", url_end, next_url_start)
        if nl_before_next != -1:
            max_end = min(max_end, nl_before_next)
        else:
            seg_end = next_url_start
            # Exclude next URL's markdown anchor "[label](" using balanced bracket depth.
            next_anchor = _find_markdown_link_open(text, next_url_start, url_end)
            if next_anchor is not None:
                seg_end = next_anchor[0]
            # Also stop at the first strong cell/clause boundary before the next URL.
            between_next = text[url_end:seg_end]
            first_seps = [pos for sep in ("|", ";", "；") if (pos := between_next.find(sep)) != -1]
            if first_seps:
                seg_end = url_end + min(first_seps)
            max_end = min(max_end, seg_end)

    if is_table_row:
        return (
            max(line_start, min_start),
            min(line_end, max_end),
            line_start,
            line_end,
            True,
        )

    # Expand backward cleanly across lines: classify the FULL preceding line so long bullets or
    # table rows (>160 chars) are never clipped mid-line and mistaken for plain prose.
    ctx_start = max(line_start, min_start)
    if min_start < line_start:
        cursor = line_start - 1  # points to '\n'
        while cursor > min_start:
            full_prev_nl = text.rfind("\n", 0, cursor)
            full_line_start = 0 if full_prev_nl == -1 else full_prev_nl + 1
            full_line = text[full_line_start:cursor]
            full_stripped = full_line.strip()
            if not full_stripped:
                break
            cand_is_heading = bool(_HEADING_RE.match(full_line))
            cand_is_table = full_stripped.startswith("|") or full_line.count("|") >= 3
            cand_is_list = bool(_LIST_ITEM_RE.match(full_line))
            if is_list_item:
                # A list item only borrows an immediately preceding heading, never a sibling bullet.
                if cand_is_heading and full_line_start >= min_start:
                    ctx_start = full_line_start
                break
            if cand_is_table or cand_is_list:
                break
            if full_line_start < min_start:
                if cand_is_heading:
                    break
                ctx_start = min_start
                break
            ctx_start = full_line_start
            if cand_is_heading or full_prev_nl == -1:
                break
            cursor = full_prev_nl

    # Expand forward cleanly without crossing blank lines, new headings, new bullets, or tables.
    ctx_end = min(line_end, max_end)
    if max_end > line_end:
        cursor = line_end + 1
        while cursor < max_end:
            next_nl = text.find("\n", cursor, max_end)
            cand_end = max_end if next_nl == -1 else next_nl
            cand_line = text[cursor:cand_end]
            cand_stripped = cand_line.strip()
            if not cand_stripped:
                break
            if (
                _HEADING_RE.match(cand_line)
                or _LIST_ITEM_RE.match(cand_line)
                or cand_stripped.startswith("|")
                or cand_line.count("|") >= 3
            ):
                break
            ctx_end = cand_end
            if next_nl == -1:
                break
            cursor = next_nl + 1

    return ctx_start, ctx_end, line_start, line_end, False


def _extract_label_from_context(
    text: str,
    *,
    anchor_text: str,
    link_ref: str | None,
    ctx_start: int,
    ctx_end: int,
    line_start: int,
    line_end: int,
    is_table_row: bool,
) -> str:
    if anchor_text and not _is_generic_anchor(anchor_text, link_ref=link_ref):
        return anchor_text[:120].rstrip()

    line_slice = text[max(line_start, ctx_start) : min(line_end, ctx_end)]
    if is_table_row:
        raw_cells = [cell.strip() for cell in line_slice.split("|")]
        meaningful_cells: list[str] = []
        for cell in raw_cells:
            cleaned = _clean_prose_text(cell)
            cleaned = _GENERIC_PREFIX_RE.sub("", cleaned).strip(" \t·:：-—–")
            if not cleaned:
                continue
            if _is_generic_anchor(cleaned, link_ref=link_ref):
                continue
            if _TABLE_STATUS_CELL_RE.fullmatch(cleaned):
                continue
            if cleaned not in meaningful_cells:
                meaningful_cells.append(cleaned)
        if meaningful_cells:
            return " · ".join(meaningful_cells[:2])[:120].rstrip()
        return ""

    cleaned_line = _clean_prose_text(line_slice)
    cleaned_line = _GENERIC_PREFIX_RE.sub("", cleaned_line).strip(" \t·:：-—–")
    if len(cleaned_line) >= 2 and not _is_generic_anchor(cleaned_line, link_ref=link_ref):
        return cleaned_line[:120].rstrip()

    # Fallback to an immediately preceding heading/title line included in ctx_start..line_start.
    if ctx_start < line_start:
        above = text[ctx_start:line_start].strip()
        if above:
            last_above = above.splitlines()[-1].strip()
            if _HEADING_RE.match(last_above) or len(last_above) <= 100:
                cleaned_above = _clean_prose_text(last_above)
                cleaned_above = _GENERIC_PREFIX_RE.sub("", cleaned_above).strip(" \t·:：-—–")
                if len(cleaned_above) >= 2 and not _is_generic_anchor(
                    cleaned_above, link_ref=link_ref
                ):
                    return cleaned_above[:120].rstrip()
    return ""


def _merge_extracted_links(existing: _ExtractedLink, incoming: _ExtractedLink) -> _ExtractedLink:
    """Keep the richest occurrence for display while preserving alternate labels/contexts for recall."""
    existing_score = (1 if existing.extracted_label else 0, len(existing.local_context))
    incoming_score = (1 if incoming.extracted_label else 0, len(incoming.local_context))
    primary, secondary = (
        (incoming, existing) if incoming_score > existing_score else (existing, incoming)
    )

    # Merge distinct folded labels (bounded).
    merged_label_folded = primary.label_folded
    if secondary.label_folded and secondary.label_folded not in merged_label_folded:
        combined_label = (
            f"{merged_label_folded}\n{secondary.label_folded}"
            if merged_label_folded
            else secondary.label_folded
        )
        merged_label_folded = combined_label[:512]

    # Merge distinct local contexts for both search recall and query-centered snippet generation.
    merged_contexts = list(primary.search_contexts)
    for ctx in secondary.search_contexts:
        if ctx and ctx not in merged_contexts and len(merged_contexts) < 4:
            merged_contexts.append(ctx)

    merged_context_folded = primary.context_folded
    if secondary.context_folded and secondary.context_folded not in merged_context_folded:
        combined_ctx = (
            f"{merged_context_folded}\n{secondary.context_folded}"
            if merged_context_folded
            else secondary.context_folded
        )
        merged_context_folded = combined_ctx[:1024]

    merged_direct_folded = primary.direct_folded
    if secondary.direct_folded and secondary.direct_folded not in merged_direct_folded:
        merged_direct_folded = f"{merged_direct_folded}\n{secondary.direct_folded}"[:512]

    return replace(
        primary,
        search_contexts=tuple(merged_contexts),
        direct_folded=merged_direct_folded,
        label_folded=merged_label_folded,
        context_folded=merged_context_folded,
    )


def _extract_links_with_context(text: str) -> list[_ExtractedLink]:
    """Extract MR and Arena/Eval links with anchor labels and anti-bleed local contexts."""
    if not text or "http" not in text.casefold():
        return []

    spans: list[tuple[int, int, Literal["mr", "arena"], str]] = []
    mr_ranges: list[tuple[int, int]] = []
    mr_parsed_cache: dict[
        str, tuple[str, str | None, str | None, str | None, str | None, str | None]
    ] = {}
    for match in _MR_URL_RE.finditer(text):
        cleaned = _clean_url(match.group(0))
        if not cleaned:
            continue
        parsed_mr = _parse_mr_url(cleaned)
        # Only claim as MR when the URL's actual path contains a valid numeric MR/PR IID;
        # query-embedded redirects (e.g. arena?redirect=https://.../merge_requests/1) stay Arena.
        if parsed_mr[3] is None:
            continue
        mr_parsed_cache[cleaned] = parsed_mr
        end = match.start() + len(cleaned)
        spans.append((match.start(), end, "mr", cleaned))
        mr_ranges.append((match.start(), end))

    for match in _ARENA_URL_RE.finditer(text):
        cleaned = _clean_url(match.group(0))
        if not cleaned:
            continue
        start = match.start()
        end = start + len(cleaned)
        if any(s <= start < e or s < end <= e for s, e in mr_ranges):
            continue
        spans.append((start, end, "arena", cleaned))

    if not spans:
        return []

    spans.sort(key=lambda item: item[0])
    by_canonical: dict[str, _ExtractedLink] = {}
    order: list[str] = []

    for idx, (start, end, link_kind, url) in enumerate(spans):
        prev_url_end = spans[idx - 1][1] if idx > 0 else 0
        next_url_start = spans[idx + 1][0] if idx + 1 < len(spans) else len(text)

        if link_kind == "mr":
            canonical_url, repo, repo_full, mr_iid, short_ref, link_ref = mr_parsed_cache[url]
        else:
            canonical_url, link_ref = _parse_arena_url(url)
            repo = None
            repo_full = None
            mr_iid = None
            short_ref = None

        if canonical_url not in by_canonical and len(order) >= _MAX_LINKS_PER_RECORD:
            continue

        anchor_text = _extract_markdown_anchor(text, start, prev_url_end)
        ctx_start, ctx_end, line_start, line_end, is_table_row = _bounded_local_window(
            text,
            start,
            end,
            prev_url_end=prev_url_end,
            next_url_start=next_url_start,
        )
        extracted_label = _extract_label_from_context(
            text,
            anchor_text=anchor_text,
            link_ref=link_ref,
            ctx_start=ctx_start,
            ctx_end=ctx_end,
            line_start=line_start,
            line_end=line_end,
            is_table_row=is_table_row,
        )
        local_context = _clean_prose_text(text[ctx_start:ctx_end])
        if len(local_context) > 360:
            local_context = local_context[:359].rstrip() + "…"

        direct_parts = [canonical_url]
        if url != canonical_url:
            direct_parts.append(url)
        if repo_full:
            direct_parts.append(repo_full)
        if link_ref:
            direct_parts.append(link_ref)
        if mr_iid:
            # Store both !IID and #IID so multi-token queries work symmetrically for GitLab & GitHub.
            direct_parts.extend((f"!{mr_iid}", f"#{mr_iid}", mr_iid))
        elif short_ref:
            direct_parts.append(short_ref)

        candidate = _ExtractedLink(
            link_kind=link_kind,
            url=canonical_url if link_kind == "mr" else url,
            canonical_url=canonical_url,
            repo=repo,
            repo_full=repo_full,
            mr_iid=mr_iid,
            short_ref=short_ref,
            link_ref=link_ref,
            anchor_text=anchor_text,
            extracted_label=extracted_label,
            local_context=local_context,
            search_contexts=(local_context,) if local_context else (),
            direct_folded="\n".join(direct_parts).casefold(),
            label_folded="\n".join(p for p in (anchor_text, extracted_label) if p).casefold(),
            context_folded=local_context.casefold(),
        )
        existing = by_canonical.get(canonical_url)
        if existing is None:
            by_canonical[canonical_url] = candidate
            order.append(canonical_url)
        else:
            by_canonical[canonical_url] = _merge_extracted_links(existing, candidate)

    return [by_canonical[key] for key in order]


def _extract_links_from_blobs(blobs: Sequence[str | None]) -> tuple[_ExtractedLink, ...]:
    by_canonical: dict[str, _ExtractedLink] = {}
    order: list[str] = []
    for blob in blobs:
        if not blob:
            continue
        for item in _extract_links_with_context(blob):
            existing = by_canonical.get(item.canonical_url)
            if existing is None:
                if len(order) >= _MAX_LINKS_PER_RECORD:
                    continue
                by_canonical[item.canonical_url] = item
                order.append(item.canonical_url)
            else:
                by_canonical[item.canonical_url] = _merge_extracted_links(existing, item)
    return tuple(by_canonical[key] for key in order)


def _extract_urls(text: str) -> list[tuple[str, str]]:
    """Return deduplicated ``(link_kind, url)`` pairs for MR/PR and Arena/Eval links."""
    return [(item.link_kind, item.url) for item in _extract_links_with_context(text)]


def _make_snippet(fields: Sequence[str | None], query: str, max_len: int = 160) -> str:
    tokens = [tok for tok in query.split() if tok]
    for raw in fields:
        if not raw:
            continue
        text = " ".join(str(raw).split())
        folded = text.casefold()
        idx = folded.find(query)
        match_len = len(query)
        if idx == -1 and len(tokens) > 1:
            for tok in tokens:
                tok_idx = folded.find(tok)
                if tok_idx != -1:
                    idx = tok_idx
                    match_len = len(tok)
                    break
        if idx == -1:
            continue
        start = max(0, idx - 48)
        end = min(len(text), idx + match_len + 92)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        snippet = f"{prefix}{text[start:end]}{suffix}"
        if len(snippet) > max_len:
            return snippet[: max_len - 1].rstrip() + "…"
        return snippet
    for raw in fields:
        if raw and str(raw).strip():
            text = " ".join(str(raw).split())
            return (text[: max_len - 1].rstrip() + "…") if len(text) > max_len else text
    return ""


def _peek_mr_snapshot(link: _ExtractedLink) -> MRStateSnapshot | None:
    if link.link_kind != "mr":
        return None
    snap = mr_status_cache.peek(link.canonical_url)
    if snap is None and link.url != link.canonical_url:
        snap = mr_status_cache.peek(link.url)
    return snap


def _classify_link_match(
    link: _ExtractedLink,
    *,
    query: str,
    tokens: tuple[str, ...],
    parent_title_branch_folded: str,
    mr_snap: MRStateSnapshot | None,
) -> tuple[int, int, str] | None:
    """Return ``(match_tier, match_subrank, match_reason)`` or ``None`` if not relevant.

    Tiers:
    - Tier 0 (``direct``): URL, ``!IID``/``IID``, repo path, or cached MR title/branch hits query.
    - Tier 1 (``context``): Markdown anchor, extracted label, or anti-bleed local context hits query.
    - Tier 2 (``source_title``): Parent task/chat title or branch hits query.
    - Body-only incidental hits outside all of the above return ``None`` (preventing flooding).
    """
    cached_title_folded = mr_snap.title.casefold() if mr_snap and mr_snap.title else ""
    cached_branch_folded = (
        mr_snap.source_branch.casefold() if mr_snap and mr_snap.source_branch else ""
    )

    # Exact MR IID match (!3976, #3976, or bare 3976) or cached MR title hit.
    if link.link_kind == "mr" and link.mr_iid:
        if query in (f"!{link.mr_iid}", f"#{link.mr_iid}", link.mr_iid):
            return 0, 0, "direct"
    if cached_title_folded and query in cached_title_folded:
        return 0, 0, "direct"
    if query in link.direct_folded or (cached_branch_folded and query in cached_branch_folded):
        return 0, 1, "direct"

    # Tier 1: anchor/extracted label or bounded local context window.
    if link.label_folded and query in link.label_folded:
        return 1, 0, "context"
    if link.context_folded and query in link.context_folded:
        return 1, 1, "context"

    # Tier 2: parent task/chat title or branch.
    if parent_title_branch_folded and query in parent_title_branch_folded:
        return 2, 0, "source_title"

    # Multi-token query support (e.g. "omni 3976" or "seed/llmserver omni").
    if len(tokens) >= 2:
        direct_all = f"{link.direct_folded}\n{cached_title_folded}\n{cached_branch_folded}"
        if all(tok in direct_all for tok in tokens):
            return 0, 2, "direct"
        direct_and_ctx = f"{direct_all}\n{link.label_folded}\n{link.context_folded}"
        if all(tok in direct_and_ctx for tok in tokens):
            return 1, 2, "context"
        combined_all = f"{direct_and_ctx}\n{parent_title_branch_folded}"
        if all(tok in combined_all for tok in tokens):
            # Matches relying on parent title stay strictly in Tier 2 so umbrella tasks remain
            # subject to _MAX_TIER2_PER_SOURCE and never outrank genuine local-context Tier 1 hits.
            has_direct_or_ctx = any(tok in direct_and_ctx for tok in tokens)
            return (2, 1, "source_title") if has_direct_or_ctx else (2, 2, "source_title")

    return None


def _build_link_display(
    link: _ExtractedLink,
    *,
    query: str,
    tokens: tuple[str, ...],
    match_tier: int,
    mr_snap: MRStateSnapshot | None,
    fallback_branch: str | None,
) -> tuple[str, bool, str, bool, str | None, str | None, str | None]:
    """Return ``(title, has_rich_title, context_snippet, has_query_context, branch, mr_state, mr_ci)``."""
    cached_title = mr_snap.title.strip() if mr_snap and mr_snap.title else ""
    if cached_title:
        title = cached_title
        has_rich_title = True
    elif link.extracted_label:
        title = link.extracted_label
        has_rich_title = True
    elif link.link_ref:
        title = link.link_ref
        has_rich_title = False
    else:
        title = link.url
        has_rich_title = False

    has_query_context = bool(
        link.search_contexts
        and (
            query in link.context_folded
            or (
                len(tokens) >= 2
                and (
                    all(tok in link.context_folded for tok in tokens)
                    or (match_tier == 1 and any(tok in link.context_folded for tok in tokens))
                )
            )
        )
    )
    if link.search_contexts:
        context_snippet = _make_snippet(link.search_contexts, query, max_len=170)
    else:
        context_snippet = ""

    branch = (
        mr_snap.source_branch.strip() if mr_snap and mr_snap.source_branch else None
    ) or fallback_branch
    mr_state = (
        mr_snap.state.strip().lower()
        if mr_snap and mr_snap.state and mr_snap.state.strip().lower() != "unknown"
        else None
    )
    mr_ci = (
        mr_snap.ci_status.strip().lower()
        if mr_snap and mr_snap.ci_status and mr_snap.ci_status.strip().lower() != "unknown"
        else None
    )
    return title, has_rich_title, context_snippet, has_query_context, branch, mr_state, mr_ci


def _record_link_candidate(
    aggregated: dict[str, _AggregatedLink],
    link: _ExtractedLink,
    *,
    query: str,
    tokens: tuple[str, ...],
    ws_id: str | None,
    ws_name: str | None,
    source_kind: str,
    source_id: str,
    source_title: str,
    parent_title_branch_folded: str,
    fallback_branch: str | None,
    updated_at_iso: str,
    updated_ts: float,
) -> tuple[int, int, str] | None:
    mr_snap = _peek_mr_snapshot(link)
    classification = _classify_link_match(
        link,
        query=query,
        tokens=tokens,
        parent_title_branch_folded=parent_title_branch_folded,
        mr_snap=mr_snap,
    )
    if classification is None:
        return None
    tier, subrank, reason = classification
    (
        title,
        has_rich_title,
        context_snippet,
        has_query_context,
        branch,
        mr_state,
        mr_ci,
    ) = _build_link_display(
        link,
        query=query,
        tokens=tokens,
        match_tier=tier,
        mr_snap=mr_snap,
        fallback_branch=fallback_branch,
    )
    source_key = (source_kind, source_id)
    existing = aggregated.get(link.canonical_url)
    if existing is None:
        aggregated[link.canonical_url] = _AggregatedLink(
            link_kind=link.link_kind,
            url=link.url,
            canonical_url=link.canonical_url,
            repo=link.repo,
            mr_iid=link.mr_iid,
            link_ref=link.link_ref,
            title=title,
            has_rich_title=has_rich_title,
            winner_has_rich_title=has_rich_title,
            context_snippet=context_snippet,
            has_query_context=has_query_context,
            source_kind=source_kind,
            source_id=source_id,
            source_title=source_title,
            workspace_id=ws_id,
            workspace_name=ws_name,
            branch=branch,
            mr_state=mr_state,
            mr_ci_status=mr_ci,
            updated_at_iso=updated_at_iso,
            best_updated_ts=updated_ts,
            latest_updated_ts=updated_ts,
            match_tier=tier,
            match_subrank=subrank,
            match_reason=reason,
            source_keys={source_key},
        )
        return classification

    existing.source_keys.add(source_key)
    if updated_ts > existing.latest_updated_ts:
        existing.latest_updated_ts = updated_ts
        existing.updated_at_iso = updated_at_iso

    new_rank = (
        tier,
        subrank,
        0 if has_query_context else 1,
        0 if has_rich_title else 1,
        -updated_ts,
    )
    cur_rank = (
        existing.match_tier,
        existing.match_subrank,
        0 if existing.has_query_context else 1,
        0 if existing.winner_has_rich_title else 1,
        -existing.best_updated_ts,
    )
    if new_rank < cur_rank:
        prev_title = existing.title
        prev_rich = existing.has_rich_title
        prev_context = existing.context_snippet
        prev_mr_state = existing.mr_state
        prev_mr_ci = existing.mr_ci_status
        prev_branch = existing.branch
        existing.source_kind = source_kind
        existing.source_id = source_id
        existing.source_title = source_title
        existing.workspace_id = ws_id
        existing.workspace_name = ws_name
        existing.title = title if (has_rich_title or not prev_rich) else prev_title
        existing.has_rich_title = has_rich_title or prev_rich
        existing.winner_has_rich_title = has_rich_title
        existing.context_snippet = context_snippet or prev_context
        existing.has_query_context = has_query_context
        existing.branch = branch or prev_branch
        existing.mr_state = mr_state or prev_mr_state
        existing.mr_ci_status = mr_ci or prev_mr_ci
        existing.best_updated_ts = updated_ts
        existing.match_tier = tier
        existing.match_subrank = subrank
        existing.match_reason = reason
    else:
        # Inherit richer display metadata without mutating winner_has_rich_title so ranking stays
        # independent of candidate iteration order.
        if has_rich_title and not existing.has_rich_title:
            existing.title = title
            existing.has_rich_title = True
        if context_snippet and not existing.context_snippet:
            existing.context_snippet = context_snippet
        if mr_state and not existing.mr_state:
            existing.mr_state = mr_state
        if mr_ci and not existing.mr_ci_status:
            existing.mr_ci_status = mr_ci
        if branch and not existing.branch:
            existing.branch = branch
    return classification


def _finalize_link_hits(
    aggregated: Mapping[str, _AggregatedLink],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Apply per-source Tier 2 diversity cap, sort globally, and serialize top ``limit`` hits."""
    if not aggregated:
        return []

    tier01: list[_AggregatedLink] = []
    tier2_by_source: dict[tuple[str, str], list[_AggregatedLink]] = defaultdict(list)
    for item in aggregated.values():
        if item.match_tier <= 1:
            tier01.append(item)
        else:
            tier2_by_source[(item.source_kind, item.source_id)].append(item)

    candidates = list(tier01)
    for items in tier2_by_source.values():
        items.sort(
            key=lambda row: (
                row.match_subrank,
                0 if row.has_rich_title else 1,
                -row.latest_updated_ts,
                row.canonical_url,
            )
        )
        candidates.extend(items[:_MAX_TIER2_PER_SOURCE])

    candidates.sort(
        key=lambda row: (
            row.match_tier,
            row.match_subrank,
            0 if row.has_query_context else 1,
            -row.latest_updated_ts,
            row.canonical_url,
        )
    )

    results: list[dict[str, Any]] = []
    for item in candidates[:limit]:
        results.append(
            {
                "kind": "link",
                "link_kind": item.link_kind,
                "id": f"{item.source_kind}:{item.source_id}:{item.canonical_url}",
                "title": item.title,
                "url": item.url,
                "link_ref": item.link_ref,
                "repo": item.repo,
                "mr_iid": item.mr_iid,
                "mr_state": item.mr_state,
                "mr_ci_status": item.mr_ci_status,
                "workspace_id": item.workspace_id,
                "workspace_name": item.workspace_name,
                "branch": item.branch,
                "status": "mr" if item.link_kind == "mr" else "arena",
                "source_kind": item.source_kind,
                "source_id": item.source_id,
                "source_title": item.source_title,
                "related_sources_count": len(item.source_keys),
                "context_snippet": item.context_snippet,
                "snippet": item.context_snippet or item.source_title,
                "updated_at": item.updated_at_iso,
                "match_tier": item.match_tier,
                "match_reason": item.match_reason,
            }
        )
    return results
