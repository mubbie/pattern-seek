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
) -> List[Dict]:
    """Run compiled patterns against a single decoded line with cheap guards."""
    matches: List[Dict] = []
    if not line:
        return matches

    for pt in compiled.pattern_types:
        if pt == "email":
            if "@" not in line:
                continue
            regex = compiled.patterns[pt]
        elif pt == "url":
            if "://" not in line and "www." not in line:
                continue
            regex = compiled.patterns[pt]
        elif pt == "ip":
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

        for match in regex.finditer(line):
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


def _add_line_span(chunk: bytes, pos: int, spans: Set[Tuple[int, int]]) -> int:
    """Record the byte span of the newline-delimited line containing pos."""
    line_start = chunk.rfind(b"\n", 0, pos) + 1
    line_end = chunk.find(b"\n", pos)
    if line_end == -1:
        line_end = len(chunk)
    spans.add((line_start, line_end))
    return line_end


def find_candidate_line_spans(
    chunk: bytes,
    compiled: CompiledSearch,
    encoding: str,
) -> Optional[List[Tuple[int, int]]]:
    """
    Find sorted (start, end) byte spans of lines in chunk that may match.

    Returns None when byte-level pre-filtering cannot safely be applied
    (for example, case-insensitive text search on non-ASCII data), signalling
    the caller to decode and scan all lines in the chunk.
    """
    spans: Set[Tuple[int, int]] = set()
    chunk_len = len(chunk)
    hex_chunk: Optional[bytes] = None
    dig_chunk: Optional[bytes] = None

    for pt in compiled.pattern_types:
        if pt == "email":
            pos = chunk.find(b"@")
            while pos != -1:
                line_end = _add_line_span(chunk, pos, spans)
                if line_end >= chunk_len:
                    break
                pos = chunk.find(b"@", line_end + 1)

        elif pt == "url":
            for needle in (b"://", b"www."):
                pos = chunk.find(needle)
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if line_end >= chunk_len:
                        break
                    pos = chunk.find(needle, line_end + 1)

        elif pt == "ip":
            pos = 0
            while pos < chunk_len:
                m = _IPV4_BYTES_PREFILTER.search(chunk, pos)
                if m is None:
                    break
                line_end = _add_line_span(chunk, m.start(), spans)
                pos = line_end + 1

            pos = chunk.find(b"::")
            while pos != -1:
                line_end = _add_line_span(chunk, pos, spans)
                if line_end >= chunk_len:
                    break
                pos = chunk.find(b"::", line_end + 1)

            if b":" in chunk:
                if hex_chunk is None:
                    hex_chunk = chunk.translate(_HEX_TABLE)
                pos = 0
                while pos < chunk_len:
                    m = _IPV6_HEX_PREFILTER.search(hex_chunk, pos)
                    if m is None:
                        break
                    line_end = _add_line_span(chunk, m.start(), spans)
                    pos = line_end + 1

        elif pt == "guid":
            if hex_chunk is None:
                hex_chunk = chunk.translate(_HEX_TABLE)
            for needle in (_GUID_HYPH_NEEDLE, _HEX32_NEEDLE):
                pos = hex_chunk.find(needle)
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if line_end >= chunk_len:
                        break
                    pos = hex_chunk.find(needle, line_end + 1)

        elif pt == "date":
            if dig_chunk is None:
                dig_chunk = chunk.translate(_DIGIT_TABLE)
            for needle in (
                _DATE_YEAR_DASH_NEEDLE,
                _DATE_DASH_YEAR_NEEDLE,
                _DATE_DELIM_YEAR_NEEDLE,
            ):
                pos = dig_chunk.find(needle)
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if line_end >= chunk_len:
                        break
                    pos = dig_chunk.find(needle, line_end + 1)

        elif pt == "text":
            if compiled.text_multiline:
                continue
            if compiled.text_pattern is not None and "\ufffd" in compiled.text_pattern:
                return None
            if compiled.case_sensitive:
                text_needle = (
                    compiled.text_latin1
                    if encoding == "latin-1"
                    else compiled.text_utf8
                )
                if not text_needle:
                    continue
                pos = chunk.find(text_needle)
                while pos != -1:
                    line_end = _add_line_span(chunk, pos, spans)
                    if line_end >= chunk_len:
                        break
                    pos = chunk.find(text_needle, line_end + 1)
            else:
                if compiled.text_ascii_lower is not None and chunk.isascii():
                    lower_chunk = chunk.lower()
                    ascii_needle = compiled.text_ascii_lower
                    pos = lower_chunk.find(ascii_needle)
                    while pos != -1:
                        line_end = _add_line_span(chunk, pos, spans)
                        if line_end >= chunk_len:
                            break
                        pos = lower_chunk.find(ascii_needle, line_end + 1)
                else:
                    return None

    if not spans:
        return []
    return sorted(spans)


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
    for line_idx, line in enumerate(text.splitlines()):
        line_num = (line_idx + 1) if line_numbers else None
        line_matches = _match_line(line, compiled, line_num)
        if line_matches:
            results.extend(line_matches)

    return results
