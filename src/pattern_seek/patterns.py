import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Pattern, Sequence, Set, Tuple, Union

from pattern_seek.regex_patterns import (
    DATE_PATTERN,
    EMAIL_PATTERN,
    GUID_PATTERN,
    IPV4_PATTERN,
    IPV6_PATTERN,
    URL_PATTERN,
)

# Pattern type mapping
PATTERN_MAP = {
    "guid": GUID_PATTERN,
    "email": EMAIL_PATTERN,
    "date": DATE_PATTERN,
    "url": URL_PATTERN,
    "ip": f"({IPV4_PATTERN}|{IPV6_PATTERN})",
}

# Pre-compiled built-in patterns
COMPILED_PATTERNS: Dict[str, Pattern[str]] = {
    pattern_type: re.compile(pattern) for pattern_type, pattern in PATTERN_MAP.items()
}

_IPV4_RE: Pattern[str] = re.compile(IPV4_PATTERN)
_IPV6_RE: Pattern[str] = re.compile(IPV6_PATTERN)

# Byte-level translation tables and fast pre-filter needles (all 1:1 byte mappings
# where newline b"\n" maps to 0 so pre-filter hits never cross line boundaries).
_HEX_TABLE = bytes(
    1 if b in b"0123456789abcdefABCDEF" else (b if b in b"-:" else 0)
    for b in range(256)
)
_DIGIT_TABLE = bytes(
    1 if b in b"0123456789" else (b if b == ord("-") else (2 if b in b"/ " else 0))
    for b in range(256)
)

_HEX32_NEEDLE = b"\x01" * 32
_GUID_HYPH_NEEDLE = b"-\x01\x01\x01\x01-\x01\x01\x01\x01-\x01\x01\x01\x01-"
_DATE_YEAR_DASH_NEEDLE = b"\x01\x01\x01\x01-"
_DATE_DASH_YEAR_NEEDLE = b"-\x01\x01\x01\x01"
_DATE_DELIM_YEAR_NEEDLE = b"\x02\x01\x01\x01\x01"

_IPV4_BYTES_PREFILTER = re.compile(rb"\.\d{1,3}\.\d{1,3}\.")
_IPV6_HEX_PREFILTER = re.compile(rb":\x01{1,4}:\x01{1,4}:\x01{1,4}:")

_DENSE_SPAN_LIMIT = 64
_IP_FLAG_V4 = 1
_IP_FLAG_V6 = 2


@dataclass(frozen=True)
class CompiledSearch:
    """Pre-validated, pre-compiled pattern configuration reused across files."""

    pattern_types: Tuple[str, ...]
    patterns: Dict[str, Pattern[str]]
    text_pattern: Optional[str] = None
    case_sensitive: bool = False
    whole_word: bool = False
    text_utf8: Optional[bytes] = None
    text_latin1: Optional[bytes] = None
    text_ascii_lower: Optional[bytes] = None
    text_multiline: bool = False
    needs_hex_table: bool = False
    needs_digit_table: bool = False


def compile_search(
    pattern_type: Union[str, Sequence[str]],
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> CompiledSearch:
    """Validate pattern types and compile any dynamic text pattern once."""
    pattern_types: Tuple[str, ...]
    if isinstance(pattern_type, str):
        pattern_types = (pattern_type,)
    else:
        pattern_types = tuple(pattern_type)

    patterns: Dict[str, Pattern[str]] = {}
    text_utf8: Optional[bytes] = None
    text_latin1: Optional[bytes] = None
    text_ascii_lower: Optional[bytes] = None
    text_multiline = False

    if "text" in pattern_types:
        if not text_pattern:
            raise ValueError("Text pattern must be provided when searching for 'text'")
        escaped = re.escape(text_pattern)
        if whole_word:
            # Use (?<!\w)...(?!\w) instead of \b...\b so non-word tokens like
            # "c++" or ".env" match properly as standalone words.
            text_regex = rf"(?<!\w){escaped}(?!\w)"
        else:
            text_regex = escaped
        flags = 0 if case_sensitive else re.IGNORECASE
        patterns["text"] = re.compile(text_regex, flags)
        text_multiline = ("\n" in text_pattern) or ("\r" in text_pattern)
        if not text_multiline:
            text_utf8 = text_pattern.encode("utf-8")
            try:
                text_latin1 = text_pattern.encode("latin-1")
            except UnicodeEncodeError:
                text_latin1 = None
            if not case_sensitive and text_pattern.isascii():
                text_ascii_lower = text_pattern.lower().encode("ascii")

    for pt in pattern_types:
        if pt == "text":
            continue
        compiled = COMPILED_PATTERNS.get(pt)
        if compiled is None:
            raise ValueError(f"Unknown pattern type: {pt}")
        patterns[pt] = compiled

    return CompiledSearch(
        pattern_types=pattern_types,
        patterns=patterns,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
        text_utf8=text_utf8,
        text_latin1=text_latin1,
        text_ascii_lower=text_ascii_lower,
        text_multiline=text_multiline,
        needs_hex_table=("guid" in pattern_types or "ip" in pattern_types),
        needs_digit_table=("date" in pattern_types),
    )


def _match_line(
    line: str,
    compiled: CompiledSearch,
    line_num: Optional[int],
    col_offset: int = 0,
    active_types: Optional[Sequence[str]] = None,
    ip_flags: int = _IP_FLAG_V4 | _IP_FLAG_V6,
    scan_start: int = 0,
    scan_starts: Optional[Dict[str, int]] = None,
) -> List[Dict]:
    """Run compiled patterns against a single decoded line with cheap guards."""
    matches: List[Dict] = []
    if not line:
        return matches

    line_len = len(line)
    pattern_types = compiled.pattern_types if active_types is None else active_types
    for pt in pattern_types:
        pos = scan_start
        if scan_starts is not None:
            pt_pos = scan_starts.get(pt, pos)
            if pt_pos > pos:
                pos = pt_pos
        if pos >= line_len:
            continue

        if pt == "email":
            if "@" not in line:
                continue
            regex = compiled.patterns[pt]
        elif pt == "url":
            if "://" not in line and "www." not in line:
                continue
            regex = compiled.patterns[pt]
        elif pt == "ip":
            if ip_flags == _IP_FLAG_V4:
                if "." not in line:
                    continue
                regex = _IPV4_RE
            elif ip_flags == _IP_FLAG_V6:
                if ":" not in line:
                    continue
                regex = _IPV6_RE
            else:
                has_dot = "." in line
                has_colon = ":" in line
                if not has_dot and not has_colon:
                    continue
                if has_dot and not has_colon:
                    regex = _IPV4_RE
                elif has_colon and not has_dot:
                    regex = _IPV6_RE
                else:
                    regex = compiled.patterns[pt]
        elif pt == "text":
            if compiled.text_multiline:
                continue
            if (
                compiled.case_sensitive
                and compiled.text_pattern is not None
                and compiled.text_pattern not in line
            ):
                continue
            regex = compiled.patterns[pt]
        else:
            regex = compiled.patterns[pt]

        match_iter = regex.finditer(line, pos) if pos > 0 else regex.finditer(line)
        for match in match_iter:
            entry: Dict = {
                "type": pt,
                "match": match.group(0),
                "start": match.start() + col_offset,
                "end": match.end() + col_offset,
            }
            if line_num is not None:
                entry["line"] = line_num
            matches.append(entry)

    return matches


def _match_chunk_text(
    text: str,
    compiled: CompiledSearch,
    start_line: int,
    active_types: Sequence[str],
    ip_flags: int = _IP_FLAG_V4 | _IP_FLAG_V6,
) -> List[Dict]:
    """
    Scan a whole decoded chunk once per active pattern type (dense-match fast path).

    Precondition: text contains no windowed/partial line and context_lines == 0.
    Produces matches in exact (line, pattern_type_order, start) order.
    """
    if not text or not active_types:
        return []

    count = text.count
    rfind = text.rfind
    single = len(active_types) == 1
    out: List[Dict] = []
    ranked: List[Tuple[int, int, Dict]] = []

    for rank, pt in enumerate(active_types):
        if pt == "text" and compiled.text_multiline:
            continue
        if pt == "ip":
            if ip_flags == _IP_FLAG_V4:
                regex = _IPV4_RE
            elif ip_flags == _IP_FLAG_V6:
                regex = _IPV6_RE
            else:
                regex = compiled.patterns[pt]
        else:
            regex = compiled.patterns[pt]

        cur_line = start_line
        last_nl = -1
        prev_pos = 0
        for match in regex.finditer(text):
            m_start = match.start()
            nl_cnt = count("\n", prev_pos, m_start)
            if nl_cnt:
                cur_line += nl_cnt
                last_nl = rfind("\n", prev_pos, m_start)
            prev_pos = m_start
            col_base = last_nl + 1
            entry: Dict = {
                "type": pt,
                "match": match.group(0),
                "start": m_start - col_base,
                "end": match.end() - col_base,
                "line": cur_line,
            }
            if single:
                out.append(entry)
            else:
                ranked.append((cur_line, rank, entry))

    if single:
        return out
    if not ranked:
        return []
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked]


def _add_line_span(chunk: bytes, pos: int, spans: Set[Tuple[int, int]]) -> int:
    """Record the byte span of the newline-delimited line containing pos."""
    line_start = chunk.rfind(b"\n", 0, pos) + 1
    line_end = chunk.find(b"\n", pos)
    if line_end == -1:
        line_end = len(chunk)
    spans.add((line_start, line_end))
    return line_end


def find_candidate_lines(
    chunk: bytes,
    compiled: CompiledSearch,
    encoding: str,
) -> Tuple[Optional[List[Tuple[int, int]]], Tuple[str, ...], int]:
    """
    Find candidate line spans and active pattern types for a byte chunk.

    Returns (spans, active_types, ip_flags):
    - spans == [] and active_types == (): zero hits in the entire chunk.
    - spans is a sorted list: sparse chunk; only decode those lines and run
      active_types.
    - spans is None: dense chunk (or pre-filter inapplicable, e.g. non-ASCII
      case-insensitive text); decode chunk once and run active_types.
    """
    spans: Set[Tuple[int, int]] = set()
    active: List[str] = []
    ip_flags = 0
    dense = False
    chunk_len = len(chunk)
    hex_chunk: Optional[bytes] = None
    dig_chunk: Optional[bytes] = None

    for pt in compiled.pattern_types:
        if pt == "email":
            pos = chunk.find(b"@")
            if pos == -1:
                continue
            active.append(pt)
            if dense:
                continue
            while pos != -1:
                line_end = _add_line_span(chunk, pos, spans)
                if len(spans) > _DENSE_SPAN_LIMIT:
                    dense = True
                    spans.clear()
                    break
                if line_end >= chunk_len:
                    break
                pos = chunk.find(b"@", line_end + 1)

        elif pt == "url":
            hit = False
            for needle in (b"://", b"www."):
                pos = chunk.find(needle)
                if pos == -1:
                    continue
                hit = True
                if dense:
                    break
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if len(spans) > _DENSE_SPAN_LIMIT:
                        dense = True
                        spans.clear()
                        break
                    if line_end >= chunk_len:
                        break
                    pos = chunk.find(needle, line_end + 1)
            if hit:
                active.append(pt)

        elif pt == "ip":
            pt_flags = 0
            m = _IPV4_BYTES_PREFILTER.search(chunk)
            if m is not None:
                pt_flags |= _IP_FLAG_V4
                if not dense:
                    pos = m.start()
                    while True:
                        line_end = _add_line_span(chunk, pos, spans)
                        if len(spans) > _DENSE_SPAN_LIMIT:
                            dense = True
                            spans.clear()
                            break
                        if line_end + 1 >= chunk_len:
                            break
                        m = _IPV4_BYTES_PREFILTER.search(chunk, line_end + 1)
                        if m is None:
                            break
                        pos = m.start()

            pos = chunk.find(b"::")
            if pos != -1:
                pt_flags |= _IP_FLAG_V6
                if not dense:
                    while pos != -1:
                        line_end = _add_line_span(chunk, pos, spans)
                        if len(spans) > _DENSE_SPAN_LIMIT:
                            dense = True
                            spans.clear()
                            break
                        if line_end >= chunk_len:
                            break
                        pos = chunk.find(b"::", line_end + 1)

            if b":" in chunk and (not dense or not (pt_flags & _IP_FLAG_V6)):
                if hex_chunk is None:
                    hex_chunk = chunk.translate(_HEX_TABLE)
                m = _IPV6_HEX_PREFILTER.search(hex_chunk)
                if m is not None:
                    pt_flags |= _IP_FLAG_V6
                    if not dense:
                        pos = m.start()
                        while True:
                            line_end = _add_line_span(chunk, pos, spans)
                            if len(spans) > _DENSE_SPAN_LIMIT:
                                dense = True
                                spans.clear()
                                break
                            if line_end + 1 >= chunk_len:
                                break
                            m = _IPV6_HEX_PREFILTER.search(hex_chunk, line_end + 1)
                            if m is None:
                                break
                            pos = m.start()

            if pt_flags:
                ip_flags = pt_flags
                active.append(pt)

        elif pt == "guid":
            if hex_chunk is None:
                hex_chunk = chunk.translate(_HEX_TABLE)
            hit = False
            for needle in (_GUID_HYPH_NEEDLE, _HEX32_NEEDLE):
                pos = hex_chunk.find(needle)
                if pos == -1:
                    continue
                hit = True
                if dense:
                    break
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if len(spans) > _DENSE_SPAN_LIMIT:
                        dense = True
                        spans.clear()
                        break
                    if line_end >= chunk_len:
                        break
                    pos = hex_chunk.find(needle, line_end + 1)
            if hit:
                active.append(pt)

        elif pt == "date":
            if dig_chunk is None:
                dig_chunk = chunk.translate(_DIGIT_TABLE)
            hit = False
            for needle in (
                _DATE_YEAR_DASH_NEEDLE,
                _DATE_DASH_YEAR_NEEDLE,
                _DATE_DELIM_YEAR_NEEDLE,
            ):
                pos = dig_chunk.find(needle)
                if pos == -1:
                    continue
                hit = True
                if dense:
                    break
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if len(spans) > _DENSE_SPAN_LIMIT:
                        dense = True
                        spans.clear()
                        break
                    if line_end >= chunk_len:
                        break
                    pos = dig_chunk.find(needle, line_end + 1)
            if hit:
                active.append(pt)

        elif pt == "text":
            if compiled.text_multiline:
                continue
            if compiled.text_pattern is not None and "\ufffd" in compiled.text_pattern:
                dense = True
                spans.clear()
                active.append(pt)
                continue
            if compiled.case_sensitive:
                text_needle = (
                    compiled.text_latin1
                    if encoding == "latin-1"
                    else compiled.text_utf8
                )
                if not text_needle:
                    continue
                pos = chunk.find(text_needle)
                if pos == -1:
                    continue
                active.append(pt)
                if dense:
                    continue
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if len(spans) > _DENSE_SPAN_LIMIT:
                        dense = True
                        spans.clear()
                        break
                    if line_end >= chunk_len:
                        break
                    pos = chunk.find(text_needle, line_end + 1)
            else:
                if compiled.text_ascii_lower is not None and chunk.isascii():
                    lower_chunk = chunk.lower()
                    ascii_needle = compiled.text_ascii_lower
                    pos = lower_chunk.find(ascii_needle)
                    if pos == -1:
                        continue
                    active.append(pt)
                    if dense:
                        continue
                    while pos != -1:
                        line_end = _add_line_span(chunk, pos, spans)
                        if len(spans) > _DENSE_SPAN_LIMIT:
                            dense = True
                            spans.clear()
                            break
                        if line_end >= chunk_len:
                            break
                        pos = lower_chunk.find(ascii_needle, line_end + 1)
                else:
                    dense = True
                    spans.clear()
                    active.append(pt)

    if not active:
        return ([], (), 0)
    if dense:
        return (None, tuple(active), ip_flags)
    return (sorted(spans), tuple(active), ip_flags)


def find_candidate_line_spans(
    chunk: bytes,
    compiled: CompiledSearch,
    encoding: str,
) -> Optional[List[Tuple[int, int]]]:
    """
    Find sorted (start, end) byte spans of lines in chunk that may match.

    Returns None when byte-level pre-filtering cannot safely be applied or when
    hit density is high enough that decoding the whole chunk is faster.
    """
    spans, _, _ = find_candidate_lines(chunk, compiled, encoding)
    return spans


def _split_universal_lines(text: str) -> List[str]:
    """Split text on universal newlines (CRLF, CR, LF) only."""
    if not text:
        return []
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def find_pattern_matches(
    text: str,
    pattern_type: Union[str, List[str]],
    line_numbers: bool = True,
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    _compiled: Optional[CompiledSearch] = None,
) -> List[Dict]:
    """
    Find all matches of the specified pattern type(s) in the text.

    Splits text using universal newlines (``\\r\\n``, ``\\r``, ``\\n``) so line
    numbers match ``search_file`` consistently across all encodings; other
    control or Unicode separator characters (e.g. ``\\v``, ``\\f``, ``\\u2028``)
    are not treated as line breaks.

    Args:
        text: The text to search in
        pattern_type: Pattern type name or list of names to search for
        line_numbers: Whether to include line numbers in the results
        text_pattern: Optional text to search for (for regular text search)
        case_sensitive: Whether text search should be case-sensitive
        whole_word: Whether to match whole words only for text search

    Returns:
        A list of dictionaries containing information about each match:
        {
            "type": pattern type (e.g., "email"),
            "match": the matched text,
            "line": line number (if line_numbers is True),
            "start": start index of the match in the line,
            "end": end index of the match in the line
        }
    """
    compiled = _compiled or compile_search(
        pattern_type,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
    )

    if not text:
        return []

    # Fast whole-text short-circuit for single-pattern searches
    if len(compiled.pattern_types) == 1:
        only = compiled.pattern_types[0]
        if only == "email" and "@" not in text:
            return []
        if only == "url" and "://" not in text and "www." not in text:
            return []
        if only == "ip" and "." not in text and ":" not in text:
            return []
        if only == "text":
            if compiled.text_multiline:
                return []
            if (
                compiled.case_sensitive
                and compiled.text_pattern is not None
                and compiled.text_pattern not in text
            ):
                return []

    results: List[Dict] = []
    for line_idx, line in enumerate(_split_universal_lines(text)):
        line_num = (line_idx + 1) if line_numbers else None
        line_matches = _match_line(line, compiled, line_num)
        if line_matches:
            results.extend(line_matches)

    return results
