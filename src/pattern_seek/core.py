import codecs
import concurrent.futures
import contextlib
import glob
import os
import pickle
import re
import signal
import stat
import sys
import zlib
from collections import deque
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from pattern_seek.output import format_file_entry
from pattern_seek.patterns import (
    CompiledSearch,
    _match_chunk_text,
    _match_line,
    compile_search,
    find_candidate_lines,
)

# Streaming I/O tuning constants
_SAMPLE_BYTES = 8192
_CHUNK_BYTES = 65536
_MAX_LINE_BYTES = 4 * 1024 * 1024
_LINE_OVERLAP_BYTES = 4096
_MAX_CONTEXT_LINE_CHARS = 32768
_WINDOW_CONTEXT_HEAD_CHARS = 4096
_WINDOW_CONTEXT_MARGIN = 256
_WINDOW_LOOKBEHIND_MARGIN = 16
_BATCH_SIZE = 32
_BATCH_MAX_BYTES = 4 * 1024 * 1024
_PACK_COMPRESS_MIN_BYTES = 4096
_FORMAT_COMPRESS_MIN_BYTES = 32768

_EMAIL_LOCAL_BYTES = frozenset(
    b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
)
_EMAIL_LOCAL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
)

# Non-text C0 control bytes (excluding \t, \n, \v, \f, \r, ESC)
_NON_TEXT_CTRL = bytes(
    b for b in range(0x20) if b not in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1B)
)
_UTF8_MULTIBYTE_RE = re.compile(
    rb"[\xc2-\xdf][\x80-\xbf]"
    rb"|[\xe0-\xef][\x80-\xbf]{2}"
    rb"|[\xf0-\xf4][\x80-\xbf]{3}"
)

# Worker process state (initialized once per worker process when workers > 1)
_WORKER_COMPILED: Optional[CompiledSearch] = None
_WORKER_CONTEXT: int = 0
_WORKER_COLORED: bool = True
_ACTIVE_NOTICES: Optional[List[str]] = None


def _emit_notices(notices: Sequence[str]) -> None:
    """Write one-line notices to stderr without aborting on closed streams."""
    for msg in notices:
        try:
            sys.stderr.write(f"{msg}\n")
        except OSError:
            pass


def _record_notice(msg: str) -> None:
    """Buffer a notice for the active batch collector, or write directly to stderr."""
    if _ACTIVE_NOTICES is not None:
        _ACTIVE_NOTICES.append(msg)
    else:
        _emit_notices((msg,))


def _validate_bomless_utf16(
    even: bytes,
    encoding: str,
    is_eof: bool,
) -> Optional[Tuple[str, int]]:
    """Validate candidate BOM-less UTF-16 bytes as plausible text (not binary)."""
    if not even:
        return None
    try:
        decoded = codecs.getincrementaldecoder(encoding)("strict").decode(
            even, final=is_eof
        )
    except UnicodeDecodeError:
        return None
    if not decoded or "\x00" in decoded:
        return None

    non_text = 0
    ascii_text = 0
    for ch in decoded:
        cp = ord(ch)
        if (cp < 0x20 and ch not in "\t\n\v\f\r\x1b") or (0x7F <= cp <= 0x9F):
            return None
        if 0x20 <= cp <= 0x7E or ch in "\t\n\r":
            ascii_text += 1
        elif not ch.isprintable() and not ch.isspace() and ch != "\x1b":
            non_text += 1

    if ascii_text < 2 or non_text > len(decoded) * 0.01:
        return None
    return (encoding, 0)


def _detect_encoding(sample: bytes, is_eof: bool) -> Optional[Tuple[str, int]]:
    """
    Inspect the initial bytes of a file to classify it as binary or detect encoding.

    Returns (encoding, bom_length) for searchable text, or None for binary files.
    """
    if not sample:
        return ("utf-8", 0)

    # Check BOMs longest-first before NUL-byte binary detection so UTF-16/UTF-32
    # text files are not misclassified as binary.
    if sample.startswith(b"\xff\xfe\x00\x00"):
        return _validate_wide_encoding(sample, "utf-32-le", 4, 4)
    if sample.startswith(b"\x00\x00\xfe\xff"):
        return _validate_wide_encoding(sample, "utf-32-be", 4, 4)
    if sample.startswith(b"\xff\xfe"):
        return _validate_wide_encoding(sample, "utf-16-le", 2, 2)
    if sample.startswith(b"\xfe\xff"):
        return _validate_wide_encoding(sample, "utf-16-be", 2, 2)
    if sample.startswith(b"\xef\xbb\xbf"):
        if b"\x00" in sample[3:]:
            return None
        return ("utf-8", 3)

    # No BOM, but contains NUL bytes: check BOM-less UTF-16 heuristic before
    # declaring binary. Do not reject unaligned 0x00 0x00 across code units
    # (e.g. ASCII 'o' [6F 00] followed by CJK U+4E00 [00 4E] or U+0100 [00 01]).
    if b"\x00" in sample:
        if len(sample) >= 4 and not (is_eof and len(sample) % 2 != 0):
            even_len = len(sample) & ~1
            even = sample[:even_len]
            even_nuls = even[0::2].count(0)
            odd_nuls = even[1::2].count(0)
            candidates: List[str] = []
            if odd_nuls >= 2 and odd_nuls > even_nuls:
                candidates.append("utf-16-le")
                if even_nuls >= 2:
                    candidates.append("utf-16-be")
            elif even_nuls >= 2 and even_nuls > odd_nuls:
                candidates.append("utf-16-be")
                if odd_nuls >= 2:
                    candidates.append("utf-16-le")
            elif odd_nuls >= 2 and even_nuls >= 2:
                candidates.extend(("utf-16-le", "utf-16-be"))
            for cand in candidates:
                res = _validate_bomless_utf16(even, cand, is_eof)
                if res is not None:
                    return res
        return None

    # No NUL bytes: reject files with excessive non-text C0 control bytes.
    ctrl_count = len(sample) - len(sample.translate(None, _NON_TEXT_CTRL))
    if sample.isascii():
        if ctrl_count > len(sample) * 0.10:
            return None
        return ("utf-8", 0)

    # Try strict UTF-8 decode (allowing an incomplete trailing char at sample boundary)
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(sample, final=is_eof)
        if ctrl_count > len(sample) * 0.10:
            return None
        return ("utf-8", 0)
    except UnicodeDecodeError:
        if ctrl_count > len(sample) * 0.05:
            return None
        # Distinguish mixed valid UTF-8 with stray corrupt bytes from pure latin-1
        if _UTF8_MULTIBYTE_RE.search(sample):
            return ("utf-8", 0)
        return ("latin-1", 0)


def _validate_wide_encoding(
    sample: bytes,
    encoding: str,
    bom_len: int,
    unit: int,
) -> Optional[Tuple[str, int]]:
    """Verify a UTF-16/UTF-32 sample decodes cleanly without embedded NULs."""
    payload = sample[bom_len:]
    if not payload:
        return (encoding, bom_len)
    usable = len(payload) - (len(payload) % unit)
    if usable == 0:
        return None
    try:
        decoded = codecs.getincrementaldecoder(encoding)("strict").decode(
            payload[:usable], final=False
        )
    except UnicodeDecodeError:
        return None
    if "\x00" in decoded:
        return None
    return (encoding, bom_len)


def _read_exact_or_eof(fd: int, size: int) -> Tuple[bytes, bool]:
    """Read up to size bytes from fd; returns (data, reached_eof)."""
    parts: List[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            return (b"".join(parts), True)
        parts.append(chunk)
        remaining -= len(chunk)
    return (b"".join(parts), False)


def _truncate_context_line(
    line: str,
    max_chars: int = _MAX_CONTEXT_LINE_CHARS,
    force_ellipsis: bool = False,
) -> str:
    """Cap a context line to a bounded length so giant lines never flood output."""
    if len(line) > max_chars:
        return line[:max_chars] + "..."
    if force_ellipsis:
        return line + "..."
    return line


def _decode_context_slice(
    buf: bytes,
    start: int,
    end: int,
    encoding: str,
    max_chars: int = _MAX_CONTEXT_LINE_CHARS,
    force_ellipsis: bool = False,
) -> str:
    """Decode a line slice for context while bounding work on gigantic lines."""
    if end > start and buf[end - 1] == 13:
        end -= 1
    byte_limit = max_chars * 4
    truncated = force_ellipsis
    if end - start > byte_limit:
        cut = start + byte_limit
        if encoding == "utf-8":
            cut = _utf8_safe_cut(buf, cut)
            if cut < start:
                cut = start
        end = cut
        truncated = True
    decoded = buf[start:end].decode(encoding, errors="replace")
    return _truncate_context_line(
        decoded, max_chars=max_chars, force_ellipsis=truncated
    )


def _make_context_line(
    line: str,
    local_start: int,
    local_end: int,
    has_prefix: bool,
    has_suffix: bool,
) -> str:
    """Return full line when short, or a bounded snippet centered on the match."""
    if not has_prefix and not has_suffix and len(line) <= _MAX_CONTEXT_LINE_CHARS:
        return line
    snip_start = max(0, local_start - _WINDOW_CONTEXT_MARGIN)
    snip_end = min(len(line), local_end + _WINDOW_CONTEXT_MARGIN)
    if snip_end - snip_start > _MAX_CONTEXT_LINE_CHARS:
        snip_end = snip_start + _MAX_CONTEXT_LINE_CHARS
    prefix = "..." if (has_prefix or snip_start > 0) else ""
    suffix = "..." if (has_suffix or snip_end < len(line)) else ""
    return f"{prefix}{line[snip_start:snip_end]}{suffix}"


def _extract_context_before(
    chunk: bytes,
    line_start: int,
    context_lines: int,
    prev_lines: Deque[str],
    encoding: str,
    first_line_override: Optional[str] = None,
) -> List[str]:
    """Collect up to context_lines decoded lines immediately before line_start."""
    collected: List[str] = []
    pos = line_start
    while len(collected) < context_lines and pos > 0:
        # pos points right after a '\n' at pos - 1
        end = pos - 1
        start = chunk.rfind(b"\n", 0, end) + 1
        if start == 0 and first_line_override is not None:
            collected.append(first_line_override)
        else:
            collected.append(_decode_context_slice(chunk, start, end, encoding))
        pos = start
    collected.reverse()
    if len(collected) < context_lines and prev_lines:
        need = context_lines - len(collected)
        prefix = list(prev_lines)[-need:]
        return prefix + collected
    return collected


def _extract_context_after(
    chunk: bytes,
    line_end: int,
    context_lines: int,
    encoding: str,
) -> List[str]:
    """Collect up to context_lines decoded lines immediately after line_end."""
    collected: List[str] = []
    chunk_len = len(chunk)
    pos = line_end + 1
    while len(collected) < context_lines and pos < chunk_len:
        nl = chunk.find(b"\n", pos)
        if nl == -1:
            collected.append(_decode_context_slice(chunk, pos, chunk_len, encoding))
            break
        collected.append(_decode_context_slice(chunk, pos, nl, encoding))
        pos = nl + 1
    return collected


def _update_tail_lines(
    chunk: bytes,
    prev_lines: Deque[str],
    context_lines: int,
    encoding: str,
    first_line_override: Optional[str] = None,
) -> None:
    """Update rolling deque with the last context_lines complete lines of chunk."""
    if context_lines <= 0 or not chunk:
        return
    # Ignore trailing '\n' so we extract actual lines, not a bogus empty line
    pos = len(chunk) - 1 if chunk.endswith(b"\n") else len(chunk)
    tail: List[str] = []
    while len(tail) < context_lines and pos >= 0:
        start = chunk.rfind(b"\n", 0, pos) + 1
        if start == 0 and first_line_override is not None:
            tail.append(first_line_override)
        else:
            tail.append(_decode_context_slice(chunk, start, pos, encoding))
        if start == 0:
            break
        pos = start - 1
    tail.reverse()
    prev_lines.extend(tail)


def _fulfill_pending_after_single(
    line_str: str,
    pending_after: List[Tuple[Dict, int]],
) -> List[Tuple[Dict, int]]:
    """Append a single context line to all pending context_after entries."""
    still_pending: List[Tuple[Dict, int]] = []
    for match, rem in pending_after:
        match["context_after"].append(line_str)
        if rem > 1:
            still_pending.append((match, rem - 1))
    return still_pending


def _fulfill_pending_after_bytes(
    chunk: bytes,
    pending_after: List[Tuple[Dict, int]],
    encoding: str,
) -> List[Tuple[Dict, int]]:
    """Fill pending context_after entries from lines at the start of chunk."""
    if not pending_after or not chunk:
        return pending_after
    max_need = max(rem for _, rem in pending_after)
    head_lines: List[str] = []
    pos = 0
    chunk_len = len(chunk)
    while len(head_lines) < max_need and pos < chunk_len:
        nl = chunk.find(b"\n", pos)
        if nl == -1:
            head_lines.append(_decode_context_slice(chunk, pos, chunk_len, encoding))
            break
        head_lines.append(_decode_context_slice(chunk, pos, nl, encoding))
        pos = nl + 1

    still_pending: List[Tuple[Dict, int]] = []
    for match, rem in pending_after:
        take = head_lines[:rem]
        match["context_after"].extend(take)
        new_rem = rem - len(take)
        if new_rem > 0:
            still_pending.append((match, new_rem))
    return still_pending


def _utf8_safe_cut(buf: bytes, cut: int) -> int:
    """Adjust cut index backwards (at most 3 bytes) to avoid splitting UTF-8 chars."""
    pos = cut
    min_pos = max(0, cut - 3)
    while pos > min_pos and (buf[pos] & 0xC0) == 0x80:
        pos -= 1
    return pos


def _utf8_trailing_incomplete_len(buf: bytes) -> int:
    """Return length (0-3) of an incomplete trailing UTF-8 sequence in buf."""
    n = len(buf)
    if n == 0 or buf[-1] < 0x80:
        return 0
    for back in range(1, min(4, n) + 1):
        b = buf[n - back]
        if (b & 0xC0) != 0x80:
            if 0xC2 <= b <= 0xDF:
                expected = 2
            elif 0xE0 <= b <= 0xEF:
                expected = 3
            elif 0xF0 <= b <= 0xF4:
                expected = 4
            else:
                return 0
            return back if back < expected else 0
    return 0


def _byte_offset_for_char(
    chunk: bytes, line_str: str, target_char: int, encoding: str
) -> int:
    """Convert a character offset in decoded line_str back to a byte offset in chunk."""
    if target_char <= 0:
        return 0
    if target_char >= len(line_str):
        return len(chunk)
    if encoding == "latin-1" or chunk.isascii():
        return target_char
    if "\ufffd" not in line_str:
        return len(line_str[:target_char].encode("utf-8"))
    lo, hi = 0, len(chunk)
    while lo < hi:
        mid = _utf8_safe_cut(chunk, (lo + hi + 1) // 2)
        if mid <= lo:
            break
        if len(chunk[:mid].decode("utf-8", errors="replace")) <= target_char:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _build_window_scan_starts(
    col_offset: int,
    scan_start: int,
    max_end: Dict[str, int],
) -> Optional[Dict[str, int]]:
    """Compute per-pattern local scan start positions for a continuation window."""
    if not max_end:
        return None
    return {
        pt: max(scan_start, prev_end - col_offset) for pt, prev_end in max_end.items()
    }


def _compute_window_split_bytes(
    buf: bytes,
    line_str: str,
    encoding: str,
    compiled: CompiledSearch,
    earliest_discarded_char: Optional[int],
) -> Tuple[int, int]:
    """
    Choose (buffer_cut, resume_cut) byte offsets for the next window.

    resume_cut is the earliest byte offset where unemitted matches can start.
    buffer_cut <= resume_cut preserves up to _WINDOW_LOOKBEHIND_MARGIN lead-in
    characters before resume_cut so regex lookbehinds remain intact while
    guaranteeing forward progress (buffer_cut >= 1).
    """
    overlap = _LINE_OVERLAP_BYTES
    if compiled.text_pattern is not None:
        text_bytes = (
            len(compiled.text_pattern)
            if encoding == "latin-1"
            else len(compiled.text_pattern.encode("utf-8"))
        )
        overlap = max(overlap, text_bytes + 64)
    max_overlap = max(1, (_MAX_LINE_BYTES * 3) // 4)
    overlap = min(overlap, max_overlap)

    default_cut = max(1, len(buf) - overlap)
    min_cut = max(1, len(buf) - max_overlap)
    resume_cut = default_cut

    if earliest_discarded_char is not None:
        discard_cut = _byte_offset_for_char(
            buf, line_str, earliest_discarded_char, encoding
        )
        if discard_cut < resume_cut:
            resume_cut = discard_cut

    # If email search is active and resume_cut lands inside a run of email
    # local-part bytes (so '@' might lie past the window end), back up to the
    # token start.
    if (
        "email" in compiled.pattern_types
        and resume_cut > min_cut
        and resume_cut < len(buf)
    ):
        if (
            buf[resume_cut - 1] in _EMAIL_LOCAL_BYTES
            and buf[resume_cut] in _EMAIL_LOCAL_BYTES
        ):
            pos = resume_cut
            while pos > min_cut and buf[pos - 1] in _EMAIL_LOCAL_BYTES:
                pos -= 1
            resume_cut = pos

    resume_cut = max(min_cut, resume_cut)
    if encoding == "utf-8" and 0 < resume_cut < len(buf):
        resume_cut = _utf8_safe_cut(buf, resume_cut)
        if resume_cut == 0:
            resume_cut = min(len(buf), min_cut)
    resume_cut = max(1, resume_cut)

    if encoding == "latin-1":
        buffer_cut = max(1, resume_cut - _WINDOW_LOOKBEHIND_MARGIN)
    else:
        pos = resume_cut
        min_pos = max(1, resume_cut - _WINDOW_LOOKBEHIND_MARGIN * 4)
        chars = 0
        while pos > min_pos and chars < _WINDOW_LOOKBEHIND_MARGIN:
            pos -= 1
            if (buf[pos] & 0xC0) != 0x80:
                chars += 1
        buffer_cut = _utf8_safe_cut(buf, pos) if pos > 1 else 1
        if buffer_cut == 0:
            buffer_cut = 1

    return (buffer_cut, resume_cut)


def _search_fd_bytes(
    fd: int,
    first_chunk: bytes,
    first_eof: bool,
    encoding: str,
    compiled: CompiledSearch,
    context_lines: int,
    file_path: str = "",
    utf8_confirmed: bool = False,
) -> List[Dict]:
    """Stream-search an ASCII-superset (UTF-8 / latin-1) file descriptor."""
    buf = first_chunk
    eof = first_eof
    line_num = 1
    matches: List[Dict] = []
    prev_lines: Deque[str] = (
        deque(maxlen=context_lines) if context_lines > 0 else deque()
    )
    pending_after: List[Tuple[Dict, int]] = []

    in_long_line = False
    long_line_col_offset = 0
    long_line_scan_start = 0
    long_line_max_end: Dict[str, int] = {}
    long_line_head: Optional[str] = None
    long_line_pending_after: List[Dict] = []

    while buf or not eof:
        while len(buf) < _CHUNK_BYTES and not eof:
            more = os.read(fd, _CHUNK_BYTES)
            if not more:
                eof = True
                break
            buf = more if not buf else (buf + more)

        if not buf:
            break

        # Split buf into a line-aligned chunk using universal newlines
        # (\r\n, \r, \n), carrying any trailing \r across chunk boundaries so
        # a \r\n split across reads counts as a single line break.
        is_window = False
        window_trailing = b""
        if eof:
            chunk = buf
            remainder = b""
            if b"\r" in chunk:
                chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        else:
            last_nl = buf.rfind(b"\n")
            cr_start = last_nl + 1
            last_cr = (
                buf.rfind(b"\r", cr_start, len(buf) - 1)
                if len(buf) - 1 > cr_start
                else -1
            )
            last_break = last_cr if last_cr != -1 else last_nl
            while last_break == -1 and len(buf) < _MAX_LINE_BYTES and not eof:
                more = os.read(fd, _CHUNK_BYTES)
                if not more:
                    eof = True
                    break
                prev_len = len(buf)
                buf += more
                nl_in_more = more.rfind(b"\n")
                if nl_in_more != -1:
                    last_nl = prev_len + nl_in_more
                    cr_start = last_nl + 1
                    last_cr = (
                        buf.rfind(b"\r", cr_start, len(buf) - 1)
                        if len(buf) - 1 > cr_start
                        else -1
                    )
                    last_break = last_cr if last_cr != -1 else last_nl
                    break
                if len(buf) > 1:
                    cr_pos = buf.rfind(b"\r", max(0, prev_len - 1), len(buf) - 1)
                    if cr_pos != -1:
                        last_break = cr_pos
                        break

            if last_break != -1:
                chunk = buf[: last_break + 1]
                remainder = buf[last_break + 1 :]
                if b"\r" in chunk:
                    chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            elif eof:
                chunk = buf
                remainder = b""
                if b"\r" in chunk:
                    chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            else:
                # Single line exceeds _MAX_LINE_BYTES: process bounded window.
                # Final split_at / remainder is chosen after scanning matches so
                # long matches straddling the default cut are not dropped.
                if buf.endswith(b"\r") and len(buf) > 1:
                    chunk = buf[:-1]
                    window_trailing = b"\r"
                else:
                    chunk = buf
                if encoding == "utf-8":
                    trim = _utf8_trailing_incomplete_len(chunk)
                    if trim and len(chunk) > trim:
                        window_trailing = chunk[-trim:] + window_trailing
                        chunk = chunk[:-trim]
                remainder = b""
                is_window = True

        # If initial sample was pure ASCII (provisional UTF-8) and a later chunk
        # contains invalid UTF-8 bytes without valid UTF-8 multibyte sequences,
        # fall back to latin-1 for this chunk and the remainder of the file.
        if encoding == "utf-8" and not chunk.isascii():
            try:
                codecs.getincrementaldecoder("utf-8")("strict").decode(
                    chunk, final=(not is_window)
                )
                utf8_confirmed = True
            except UnicodeDecodeError:
                if not utf8_confirmed and not _UTF8_MULTIBYTE_RE.search(chunk):
                    encoding = "latin-1"
                    label = file_path or "<file>"
                    _record_notice(
                        f"Notice: {label}: invalid UTF-8 detected, "
                        "falling back to latin-1"
                    )

        # Handle context hand-off around windowed lines and chunk boundaries.
        if context_lines > 0:
            if not in_long_line and is_window:
                long_line_head = _decode_context_slice(
                    chunk,
                    0,
                    len(chunk),
                    encoding,
                    max_chars=_WINDOW_CONTEXT_HEAD_CHARS,
                    force_ellipsis=True,
                )
                if pending_after:
                    pending_after = _fulfill_pending_after_single(
                        long_line_head, pending_after
                    )
            elif not in_long_line and not is_window:
                if pending_after:
                    pending_after = _fulfill_pending_after_bytes(
                        chunk, pending_after, encoding
                    )
            elif in_long_line and not is_window:
                first_nl = chunk.find(b"\n")
                if pending_after and first_nl != -1 and first_nl + 1 < len(chunk):
                    pending_after = _fulfill_pending_after_bytes(
                        chunk[first_nl + 1 :], pending_after, encoding
                    )
                if long_line_pending_after:
                    after_long = (
                        _extract_context_after(chunk, first_nl, context_lines, encoding)
                        if first_nl != -1
                        else []
                    )
                    rem_after_long = context_lines - len(after_long)
                    for m in long_line_pending_after:
                        m["context_after"] = list(after_long)
                        if rem_after_long > 0:
                            pending_after.append((m, rem_after_long))
                    long_line_pending_after.clear()

        spans, active_types, ip_flags = find_candidate_lines(chunk, compiled, encoding)
        earliest_discarded_char: Optional[int] = None
        window_line_str = ""

        def _filter_window_matches(
            raw_matches: List[Dict], line_char_len: int
        ) -> List[Dict]:
            nonlocal earliest_discarded_char
            if not is_window and not in_long_line:
                return raw_matches
            safe_margin = min(
                256, max(16, _LINE_OVERLAP_BYTES // 8), max(1, line_char_len // 4)
            )
            safe_end = (
                long_line_col_offset + line_char_len - safe_margin
                if is_window
                else None
            )
            filtered: List[Dict] = []
            for m in raw_matches:
                pt = m["type"]
                if (
                    in_long_line
                    and m["start"] < long_line_col_offset + long_line_scan_start
                ):
                    continue
                if safe_end is not None and m["end"] > safe_end:
                    local_start = m["start"] - long_line_col_offset
                    if (
                        earliest_discarded_char is None
                        or local_start < earliest_discarded_char
                    ):
                        earliest_discarded_char = local_start
                    continue
                prev_end = long_line_max_end.get(pt, -1)
                if m["start"] < prev_end:
                    continue
                if m["end"] > prev_end:
                    long_line_max_end[pt] = m["end"]
                filtered.append(m)
            return filtered

        first_override = long_line_head if (in_long_line and not is_window) else None

        if spans is None:
            # Dense chunk or pre-filter fallback: decode chunk once.
            text = chunk.decode(encoding, errors="replace")
            if not is_window and not in_long_line and context_lines == 0:
                matches.extend(
                    _match_chunk_text(
                        text,
                        compiled,
                        line_num,
                        active_types=active_types,
                        ip_flags=ip_flags,
                    )
                )
                line_num += chunk.count(b"\n")
                if not chunk.endswith(b"\n"):
                    line_num += 1
            else:
                raw_lines = text.split("\n")
                if chunk.endswith(b"\n"):
                    raw_lines.pop()
                for idx, line_str in enumerate(raw_lines):
                    if is_window and idx == 0:
                        window_line_str = line_str
                    cur_line = line_num + idx
                    is_long_piece = (in_long_line or is_window) and idx == 0
                    is_cont = in_long_line and idx == 0
                    col_off = long_line_col_offset if is_cont else 0
                    scan_start = long_line_scan_start if is_cont else 0
                    scan_starts = (
                        _build_window_scan_starts(
                            col_off, scan_start, long_line_max_end
                        )
                        if is_cont
                        else None
                    )
                    line_matches = _match_line(
                        line_str,
                        compiled,
                        cur_line,
                        col_offset=col_off,
                        active_types=active_types,
                        ip_flags=ip_flags,
                        scan_start=scan_start,
                        scan_starts=scan_starts,
                    )
                    if idx == 0 and line_matches:
                        line_matches = _filter_window_matches(
                            line_matches, len(line_str)
                        )
                    if line_matches and context_lines > 0:
                        if is_long_piece:
                            before_local = list(prev_lines)
                        else:
                            before_start = max(0, idx - context_lines)
                            before_local = []
                            for bi in range(before_start, idx):
                                if bi == 0 and first_override is not None:
                                    before_local.append(first_override)
                                else:
                                    before_local.append(
                                        _truncate_context_line(raw_lines[bi])
                                    )
                            if len(before_local) < context_lines and prev_lines:
                                need = context_lines - len(before_local)
                                before_local = list(prev_lines)[-need:] + before_local
                        if is_window:
                            after_local = []
                        else:
                            after_local = [
                                _truncate_context_line(ln)
                                for ln in raw_lines[idx + 1 : idx + 1 + context_lines]
                            ]
                        rem_after = context_lines - len(after_local)
                        for m in line_matches:
                            m["context_line"] = _make_context_line(
                                line_str,
                                m["start"] - col_off,
                                m["end"] - col_off,
                                has_prefix=(in_long_line and idx == 0),
                                has_suffix=is_window,
                            )
                            m["context_before"] = list(before_local)
                            m["context_after"] = list(after_local)
                            if is_window:
                                long_line_pending_after.append(m)
                            elif rem_after > 0:
                                pending_after.append((m, rem_after))
                    matches.extend(line_matches)
                if not is_window:
                    if context_lines > 0:
                        start_idx = max(0, len(raw_lines) - context_lines)
                        for bi in range(start_idx, len(raw_lines)):
                            if bi == 0 and first_override is not None:
                                prev_lines.append(first_override)
                            else:
                                prev_lines.append(_truncate_context_line(raw_lines[bi]))
                    line_num += len(raw_lines)
                    in_long_line = False
                    long_line_col_offset = 0
                    long_line_scan_start = 0
                    long_line_max_end.clear()
                    long_line_head = None
                else:
                    buffer_cut, resume_cut = _compute_window_split_bytes(
                        chunk,
                        window_line_str,
                        encoding,
                        compiled,
                        earliest_discarded_char,
                    )
                    remainder = chunk[buffer_cut:] + window_trailing
                    new_offset = long_line_col_offset + len(
                        chunk[:buffer_cut].decode(encoding, errors="replace")
                    )
                    lead_in_chars = len(
                        chunk[buffer_cut:resume_cut].decode(encoding, errors="replace")
                    )
                    long_line_col_offset = new_offset
                    long_line_scan_start = lead_in_chars
                    in_long_line = True
        else:
            # Fast path: only decode and run regexes on candidate lines
            if spans:
                cur_offset = 0
                cur_line = line_num
                for lstart, lend in spans:
                    cur_line += chunk.count(b"\n", cur_offset, lstart)
                    cur_offset = lstart
                    line_str = chunk[lstart:lend].decode(encoding, errors="replace")
                    if is_window and lstart == 0:
                        window_line_str = line_str
                    is_cont = in_long_line and lstart == 0
                    col_off = long_line_col_offset if is_cont else 0
                    scan_start = long_line_scan_start if is_cont else 0
                    scan_starts = (
                        _build_window_scan_starts(
                            col_off, scan_start, long_line_max_end
                        )
                        if is_cont
                        else None
                    )
                    line_matches = _match_line(
                        line_str,
                        compiled,
                        cur_line,
                        col_offset=col_off,
                        active_types=active_types,
                        ip_flags=ip_flags,
                        scan_start=scan_start,
                        scan_starts=scan_starts,
                    )
                    if lstart == 0 and line_matches:
                        line_matches = _filter_window_matches(
                            line_matches, len(line_str)
                        )
                    if line_matches and context_lines > 0:
                        ctx_before = (
                            list(prev_lines)
                            if ((in_long_line or is_window) and lstart == 0)
                            else _extract_context_before(
                                chunk,
                                lstart,
                                context_lines,
                                prev_lines,
                                encoding,
                                first_line_override=first_override,
                            )
                        )
                        ctx_after = (
                            []
                            if is_window
                            else _extract_context_after(
                                chunk, lend, context_lines, encoding
                            )
                        )
                        rem_after = context_lines - len(ctx_after)
                        for m in line_matches:
                            m["context_line"] = _make_context_line(
                                line_str,
                                m["start"] - col_off,
                                m["end"] - col_off,
                                has_prefix=(in_long_line and lstart == 0),
                                has_suffix=is_window,
                            )
                            m["context_before"] = list(ctx_before)
                            m["context_after"] = list(ctx_after)
                            if is_window:
                                long_line_pending_after.append(m)
                            elif rem_after > 0:
                                pending_after.append((m, rem_after))
                    matches.extend(line_matches)

                if not is_window:
                    if context_lines > 0:
                        _update_tail_lines(
                            chunk,
                            prev_lines,
                            context_lines,
                            encoding,
                            first_line_override=first_override,
                        )
                    line_num = cur_line + chunk.count(b"\n", cur_offset)
                    in_long_line = False
                    long_line_col_offset = 0
                    long_line_scan_start = 0
                    long_line_max_end.clear()
                    long_line_head = None
                else:
                    buffer_cut, resume_cut = _compute_window_split_bytes(
                        chunk,
                        window_line_str,
                        encoding,
                        compiled,
                        earliest_discarded_char,
                    )
                    remainder = chunk[buffer_cut:] + window_trailing
                    new_offset = long_line_col_offset + len(
                        chunk[:buffer_cut].decode(encoding, errors="replace")
                    )
                    lead_in_chars = len(
                        chunk[buffer_cut:resume_cut].decode(encoding, errors="replace")
                    )
                    long_line_col_offset = new_offset
                    long_line_scan_start = lead_in_chars
                    in_long_line = True
            else:
                # Zero candidate hits in this entire chunk
                if not is_window:
                    if context_lines > 0:
                        _update_tail_lines(
                            chunk,
                            prev_lines,
                            context_lines,
                            encoding,
                            first_line_override=first_override,
                        )
                    line_num += chunk.count(b"\n")
                    in_long_line = False
                    long_line_col_offset = 0
                    long_line_scan_start = 0
                    long_line_max_end.clear()
                    long_line_head = None
                else:
                    buffer_cut, resume_cut = _compute_window_split_bytes(
                        chunk,
                        "",
                        encoding,
                        compiled,
                        None,
                    )
                    remainder = chunk[buffer_cut:] + window_trailing
                    new_offset = long_line_col_offset + len(
                        chunk[:buffer_cut].decode(encoding, errors="replace")
                    )
                    lead_in_chars = len(
                        chunk[buffer_cut:resume_cut].decode(encoding, errors="replace")
                    )
                    long_line_col_offset = new_offset
                    long_line_scan_start = lead_in_chars
                    in_long_line = True

        buf = remainder

    return matches


def _compute_window_split_text(
    text: str,
    max_chars: int,
    overlap_chars: int,
    compiled: CompiledSearch,
    earliest_discarded_char: Optional[int],
) -> Tuple[int, int]:
    """
    Choose (buffer_cut, resume_cut) char offsets for the next text window.

    resume_cut is the earliest char offset where unemitted matches can start.
    buffer_cut <= resume_cut preserves up to _WINDOW_LOOKBEHIND_MARGIN lead-in
    characters before resume_cut so regex lookbehinds remain intact.
    """
    max_overlap = max(1, (max_chars * 3) // 4)
    eff_overlap = min(overlap_chars, max_overlap)
    default_cut = max(1, len(text) - eff_overlap)
    min_cut = max(1, len(text) - max_overlap)
    resume_cut = default_cut

    if earliest_discarded_char is not None and earliest_discarded_char < resume_cut:
        resume_cut = earliest_discarded_char

    if (
        "email" in compiled.pattern_types
        and resume_cut > min_cut
        and resume_cut < len(text)
    ):
        if (
            text[resume_cut - 1] in _EMAIL_LOCAL_CHARS
            and text[resume_cut] in _EMAIL_LOCAL_CHARS
        ):
            pos = resume_cut
            while pos > min_cut and text[pos - 1] in _EMAIL_LOCAL_CHARS:
                pos -= 1
            resume_cut = pos

    resume_cut = max(1, max(min_cut, resume_cut))
    buffer_cut = max(1, resume_cut - _WINDOW_LOOKBEHIND_MARGIN)
    return (buffer_cut, resume_cut)


def _search_fd_text(
    fd: int,
    first_chunk: bytes,
    first_eof: bool,
    encoding: str,
    compiled: CompiledSearch,
    context_lines: int,
) -> List[Dict]:
    """Stream-search a wide-encoded (UTF-16 / UTF-32) file descriptor."""
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    matches: List[Dict] = []
    prev_lines: Deque[str] = (
        deque(maxlen=context_lines) if context_lines > 0 else deque()
    )
    pending_after: List[Tuple[Dict, int]] = []

    raw: Optional[bytes] = first_chunk
    eof = first_eof
    carry = ""
    line_num = 1
    in_long_line = False
    long_line_col_offset = 0
    long_line_scan_start = 0
    long_line_max_end: Dict[str, int] = {}
    long_line_head: Optional[str] = None
    long_line_pending_after: List[Dict] = []
    max_chars = max(64, _MAX_LINE_BYTES // 2)
    overlap_chars = max(32, _LINE_OVERLAP_BYTES // 2)
    if compiled.text_pattern is not None:
        overlap_chars = max(overlap_chars, len(compiled.text_pattern) + 64)

    while True:
        if raw is None:
            if eof:
                break
            chunk_bytes = os.read(fd, _CHUNK_BYTES)
            if not chunk_bytes:
                eof = True
                decoded = decoder.decode(b"", final=True)
            else:
                decoded = decoder.decode(chunk_bytes, final=False)
        else:
            decoded = decoder.decode(raw, final=eof)
            raw = None

        text = carry + decoded
        if not text:
            if eof:
                break
            continue

        # Normalize \r\n and standalone \r
        trailing_cr = ""
        if "\r" in text:
            if not eof and text.endswith("\r"):
                trailing_cr = "\r"
                text = text[:-1]
            text = text.replace("\r\n", "\n").replace("\r", "\n")

        is_window = False
        if eof:
            lines = text.split("\n")
            if text.endswith("\n"):
                lines.pop()
            next_carry = ""
        else:
            last_nl = text.rfind("\n")
            if last_nl != -1:
                lines = text[:last_nl].split("\n")
                next_carry = text[last_nl + 1 :] + trailing_cr
            elif len(text) >= max_chars:
                lines = [text]
                next_carry = ""
                is_window = True
            else:
                carry = text + trailing_cr
                continue

        for idx, line_str in enumerate(lines):
            if is_window:
                if context_lines > 0 and not in_long_line:
                    long_line_head = _truncate_context_line(
                        line_str[:_WINDOW_CONTEXT_HEAD_CHARS],
                        max_chars=_WINDOW_CONTEXT_HEAD_CHARS,
                        force_ellipsis=True,
                    )
                    if pending_after:
                        pending_after = _fulfill_pending_after_single(
                            long_line_head, pending_after
                        )
            elif pending_after and not (in_long_line and idx == 0):
                pending_after = _fulfill_pending_after_single(
                    _truncate_context_line(line_str), pending_after
                )

            is_cont = in_long_line and idx == 0
            col_off = long_line_col_offset if is_cont else 0
            scan_start = long_line_scan_start if is_cont else 0
            scan_starts = (
                _build_window_scan_starts(col_off, scan_start, long_line_max_end)
                if is_cont
                else None
            )
            line_matches = _match_line(
                line_str,
                compiled,
                line_num,
                col_offset=col_off,
                scan_start=scan_start,
                scan_starts=scan_starts,
            )
            earliest_discarded_char: Optional[int] = None
            safe_end: Optional[int] = None
            if (is_window or in_long_line) and idx == 0:
                safe_margin = min(
                    256,
                    max(16, overlap_chars // 4),
                    max(1, len(line_str) // 4),
                )
                safe_end = (
                    long_line_col_offset + len(line_str) - safe_margin
                    if is_window
                    else None
                )
                if line_matches:
                    filtered: List[Dict] = []
                    for m in line_matches:
                        pt = m["type"]
                        if (
                            in_long_line
                            and m["start"] < long_line_col_offset + long_line_scan_start
                        ):
                            continue
                        if safe_end is not None and m["end"] > safe_end:
                            local_start = m["start"] - long_line_col_offset
                            if (
                                earliest_discarded_char is None
                                or local_start < earliest_discarded_char
                            ):
                                earliest_discarded_char = local_start
                            continue
                        prev_end = long_line_max_end.get(pt, -1)
                        if m["start"] < prev_end:
                            continue
                        if m["end"] > prev_end:
                            long_line_max_end[pt] = m["end"]
                        filtered.append(m)
                    line_matches = filtered

            if line_matches and context_lines > 0:
                ctx_before = list(prev_lines)
                for m in line_matches:
                    m["context_line"] = _make_context_line(
                        line_str,
                        m["start"] - col_off,
                        m["end"] - col_off,
                        has_prefix=(in_long_line and idx == 0),
                        has_suffix=is_window,
                    )
                    m["context_before"] = list(ctx_before)
                    m["context_after"] = []
                    if is_window:
                        long_line_pending_after.append(m)
                    else:
                        pending_after.append((m, context_lines))
            matches.extend(line_matches)

            if not is_window:
                if context_lines > 0:
                    if in_long_line and idx == 0:
                        if long_line_pending_after:
                            for m in long_line_pending_after:
                                pending_after.append((m, context_lines))
                            long_line_pending_after.clear()
                        prev_lines.append(
                            long_line_head
                            if long_line_head is not None
                            else _truncate_context_line(line_str)
                        )
                    else:
                        prev_lines.append(_truncate_context_line(line_str))
                line_num += 1
                in_long_line = False
                long_line_col_offset = 0
                long_line_scan_start = 0
                long_line_max_end.clear()
                long_line_head = None
            else:
                buffer_cut, resume_cut = _compute_window_split_text(
                    text, max_chars, overlap_chars, compiled, earliest_discarded_char
                )
                next_carry = text[buffer_cut:] + trailing_cr
                in_long_line = True
                long_line_col_offset += buffer_cut
                long_line_scan_start = resume_cut - buffer_cut

        carry = next_carry
        if eof and not carry:
            break

    return matches


def _search_file_compiled(
    file_path: Union[str, os.PathLike],
    compiled: CompiledSearch,
    context_lines: int = 0,
) -> List[Dict]:
    """Open and stream-search a single regular file safely without hanging on FIFOs."""
    path_str = os.fspath(file_path)
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path_str, open_flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(f"Is a directory: {path_str}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {path_str}")
        if hasattr(os, "set_blocking"):
            try:
                os.set_blocking(fd, True)
            except OSError:
                pass

        # Read first chunk (up to 64 KiB so small files finish in a single read)
        sample_chunk, eof = _read_exact_or_eof(fd, _CHUNK_BYTES)
        if not sample_chunk:
            return []

        sample_slice = sample_chunk[:_SAMPLE_BYTES]
        detected = _detect_encoding(
            sample_slice,
            is_eof=(eof and len(sample_chunk) <= _SAMPLE_BYTES),
        )
        if detected is None:
            _record_notice(f"Skipping binary file: {path_str}")
            return []

        encoding, bom_len = detected
        first_payload = sample_chunk[bom_len:]

        if encoding in ("utf-8", "latin-1"):
            utf8_confirmed = encoding == "utf-8" and (
                bom_len > 0 or not sample_slice.isascii()
            )
            return _search_fd_bytes(
                fd,
                first_payload,
                eof,
                encoding,
                compiled,
                context_lines,
                file_path=path_str,
                utf8_confirmed=utf8_confirmed,
            )
        return _search_fd_text(
            fd, first_payload, eof, encoding, compiled, context_lines
        )
    finally:
        os.close(fd)


def search_file(
    file_path: Union[str, os.PathLike],
    pattern_type: Union[str, List[str]],
    context_lines: int = 0,
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> List[Dict]:
    """
    Search a file for patterns of the specified type(s).

    Streams input in bounded chunks (holding per-file matches in memory), skips
    binary files, handles UTF-8, UTF-16, UTF-32, latin-1, and invalid UTF-8
    without crashing, splits lines using universal newlines (``\\r\\n``,
    ``\\r``, ``\\n``) consistently across all encodings, and refuses to block
    on FIFOs or device files.
    """
    if context_lines < 0:
        raise ValueError("context_lines must be >= 0")
    compiled = compile_search(
        pattern_type,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
    )
    return _search_file_compiled(file_path, compiled, context_lines=context_lines)


def _walk_directory(
    root_dir: str, include_size: bool = False
) -> Iterator[Tuple[str, str, Union[bool, str], int]]:
    """
    Iteratively walk a directory using os.scandir without following dir symlinks.

    Yields ("file", path, True, size) for discovered regular files (or symlinks
    to regular files) and ("error", dir_path, message, 0) for unreadable dirs.
    """
    # Stack holds directories to visit in deterministic DFS order
    stack: List[str] = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except FileNotFoundError:
            # Directory vanished mid-walk
            continue
        except OSError as exc:
            yield ("error", current, str(exc), 0)
            continue

        entries.sort(key=lambda e: e.name)
        subdirs: List[str] = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    # Do not follow directory symlinks; follow file symlinks safely
                    if entry.is_dir(follow_symlinks=True):
                        continue
                    if entry.is_file(follow_symlinks=True):
                        size = 0
                        if include_size:
                            try:
                                size = entry.stat(follow_symlinks=True).st_size
                            except FileNotFoundError:
                                continue
                            except OSError:
                                size = 0
                        yield ("file", entry.path, True, size)
                elif entry.is_dir(follow_symlinks=False):
                    subdirs.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    size = 0
                    if include_size:
                        try:
                            size = entry.stat(follow_symlinks=False).st_size
                        except FileNotFoundError:
                            continue
                        except OSError:
                            size = 0
                    yield ("file", entry.path, True, size)
            except OSError:
                # Broken symlink, symlink loop (ELOOP), or vanished entry
                continue

        # Push in reverse sorted order so stack.pop() visits in ascending order
        for subdir in reversed(subdirs):
            stack.append(subdir)


def _iter_discovered_entries(
    path: Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]],
    include_size: bool = False,
) -> Iterator[Tuple[str, str, Union[bool, str], int]]:
    """
    Discover files (and unreadable directory errors) across paths/dirs/globs.

    Yields:
        ("file", file_path, from_walk_bool, size_bytes)
        ("error", dir_path, error_message, 0)
    """
    entries = [path] if isinstance(path, (str, os.PathLike)) else list(path)
    for raw_entry in entries:
        entry = os.fspath(raw_entry)
        try:
            os.lstat(entry)
        except FileNotFoundError:
            if glob.has_magic(entry):
                for matched in sorted(glob.glob(entry, recursive=True)):
                    try:
                        mst = os.stat(matched)
                    except OSError:
                        continue
                    if stat.S_ISDIR(mst.st_mode):
                        yield from _walk_directory(matched, include_size=include_size)
                    elif stat.S_ISREG(mst.st_mode):
                        yield ("file", matched, True, mst.st_size)
                continue
            raise ValueError(f"Path not found: {entry}")

        # Entry exists (at least as a symlink); follow symlinks for explicit args
        try:
            st = os.stat(entry)
        except FileNotFoundError:
            raise ValueError(f"Broken symlink: {entry}")
        except OSError:
            raise

        if stat.S_ISDIR(st.st_mode):
            yield from _walk_directory(entry, include_size=include_size)
        elif stat.S_ISREG(st.st_mode):
            yield ("file", entry, False, st.st_size)
        else:
            raise ValueError(f"Not a regular file: {entry}")


def _process_single_file(
    file_path: str,
    from_walk: bool,
    compiled: CompiledSearch,
    context_lines: int,
    notices: Optional[List[str]] = None,
) -> Optional[Dict]:
    """Search one file, returning a result dict or None if it vanished mid-walk."""
    global _ACTIVE_NOTICES
    prev_notices = _ACTIVE_NOTICES
    if notices is not None:
        _ACTIVE_NOTICES = notices
    try:
        file_matches = _search_file_compiled(
            file_path, compiled, context_lines=context_lines
        )
        return {"file": file_path, "matches": file_matches}
    except FileNotFoundError:
        if from_walk:
            return None
        return {"file": file_path, "error": f"File not found: {file_path}"}
    except Exception as exc:
        return {"file": file_path, "error": str(exc)}
    finally:
        _ACTIVE_NOTICES = prev_notices


def _init_worker(
    pattern_types: Tuple[str, ...],
    text_pattern: Optional[str],
    case_sensitive: bool,
    whole_word: bool,
    context_lines: int,
    colored: bool = True,
) -> None:
    global _WORKER_COMPILED, _WORKER_CONTEXT, _WORKER_COLORED
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (AttributeError, ValueError, OSError):
        pass
    if hasattr(signal, "pthread_sigmask") and hasattr(signal, "SIGINT"):
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
        except OSError:
            pass
    _WORKER_COMPILED = compile_search(
        pattern_types,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
    )
    _WORKER_CONTEXT = context_lines
    _WORKER_COLORED = colored


@contextlib.contextmanager
def _block_sigint_for_spawn() -> Iterator[None]:
    """
    Block SIGINT while spawning workers so children inherit it masked without
    dropping a Ctrl-C delivered to the parent process.
    """
    if hasattr(signal, "pthread_sigmask") and hasattr(signal, "SIGINT"):
        try:
            prev_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        except OSError:
            yield
            return
        try:
            yield
        finally:
            if signal.SIGINT not in prev_mask:
                try:
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
                except OSError:
                    pass
        return

    if not hasattr(signal, "SIGINT") or not hasattr(signal, "SIG_IGN"):
        yield
        return
    try:
        prev = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (AttributeError, ValueError, OSError):
        yield
        return
    try:
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, prev)
        except (AttributeError, ValueError, OSError):
            pass


def _ensure_resource_tracker_running() -> None:
    """
    Pre-start multiprocessing's resource_tracker on POSIX before masking SIGINT.

    On Python 3.10, ResourceTracker.ensure_running() unconditionally unblocks
    SIGINT in its finally block, which would otherwise clear a caller's SIG_BLOCK
    mask right before the first worker spawns.
    """
    if not hasattr(signal, "pthread_sigmask"):
        return
    try:
        from multiprocessing import resource_tracker

        resource_tracker.ensure_running()
    except Exception:
        pass


def _shutdown_pool_immediately(
    pool: concurrent.futures.ProcessPoolExecutor,
) -> None:
    """Cancel queued work and terminate worker processes promptly on interrupt."""
    with _block_sigint_for_spawn():
        procs_map = getattr(pool, "_processes", None)
        procs = list(procs_map.values()) if isinstance(procs_map, dict) else []
        mgr = getattr(pool, "_executor_manager_thread", None)
        mgr_procs = getattr(mgr, "processes", None)
        if isinstance(mgr_procs, dict):
            seen = {id(p) for p in procs}
            for p in list(mgr_procs.values()):
                if id(p) not in seen:
                    procs.append(p)
                    seen.add(id(p))
        result_queue = getattr(pool, "_result_queue", None)
        call_queue = getattr(pool, "_call_queue", None)

        # Prevent call_queue's feeder thread from blocking manager exit without
        # closing call_queue while the manager thread may still put sentinels.
        if call_queue is not None:
            try:
                call_queue.cancel_join_thread()
            except (OSError, ValueError):
                pass

        if hasattr(pool, "terminate_workers"):
            try:
                pool.terminate_workers()
            except Exception:
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=False, cancel_futures=True)

        for proc in procs:
            try:
                if proc.is_alive():
                    proc.terminate()
            except (OSError, ValueError):
                pass
        for proc in procs:
            try:
                proc.join(timeout=0.5)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=0.2)
            except (OSError, ValueError):
                pass

        # Close the parent's copy of result_queue._writer so the manager thread
        # blocked in result_reader.recv() on a partial write receives EOF
        # instead of deadlocking during interpreter shutdown (_python_exit).
        if result_queue is not None:
            writer = getattr(result_queue, "_writer", None)
            if writer is not None:
                try:
                    writer.close()
                except (OSError, ValueError):
                    pass

        if mgr is not None and mgr.is_alive():
            mgr.join(timeout=1.0)


def _worker_search_batch(
    batch: List[Tuple[str, bool]],
) -> List[Tuple[int, str, Any, List[str]]]:
    """Search a batch of files and pack per-file matches into compact bytes."""
    assert _WORKER_COMPILED is not None
    out: List[Tuple[int, str, Any, List[str]]] = []
    has_ctx = _WORKER_CONTEXT > 0
    for file_path, from_walk in batch:
        notices: List[str] = []
        res = _process_single_file(
            file_path, from_walk, _WORKER_COMPILED, _WORKER_CONTEXT, notices=notices
        )
        if res is None:
            if notices:
                out.append((0, "", None, notices))
            continue
        if "error" in res:
            out.append((1, res["file"], res["error"], notices))
            continue
        file_matches = res["matches"]
        if not file_matches:
            out.append((2, res["file"], None, notices))
            continue
        if has_ctx:
            compact = [
                (
                    m["type"],
                    m["match"],
                    m["line"],
                    m["start"],
                    m["end"],
                    m["context_line"],
                    m["context_before"],
                    m["context_after"],
                )
                for m in file_matches
            ]
        else:
            compact = [
                (m["type"], m["match"], m["line"], m["start"], m["end"])
                for m in file_matches
            ]
        del file_matches, res
        raw = pickle.dumps(compact, protocol=pickle.HIGHEST_PROTOCOL)
        del compact
        if len(raw) >= _PACK_COMPRESS_MIN_BYTES:
            out.append((3, file_path, zlib.compress(raw, 1), notices))
        else:
            out.append((4, file_path, raw, notices))
        del raw
    return out


def _yield_packed_batch(
    batch_results: List[Tuple[int, str, Any, List[str]]],
    has_context: bool,
) -> Iterator[Dict]:
    """Emit notices and unpack one file's matches at a time."""
    for tag, file_path, payload, notices in batch_results:
        if notices:
            _emit_notices(notices)
        if tag == 0:
            continue
        if tag == 1:
            yield {"file": file_path, "error": payload}
            continue
        if tag == 2:
            yield {"file": file_path, "matches": []}
            continue
        raw = zlib.decompress(payload) if tag == 3 else payload
        compact = pickle.loads(raw)
        del raw
        if has_context:
            matches = [
                {
                    "type": pt,
                    "match": match,
                    "start": start,
                    "end": end,
                    "line": line,
                    "context_line": ctx_line,
                    "context_before": ctx_before,
                    "context_after": ctx_after,
                }
                for (
                    pt,
                    match,
                    line,
                    start,
                    end,
                    ctx_line,
                    ctx_before,
                    ctx_after,
                ) in compact
            ]
        else:
            matches = [
                {
                    "type": pt,
                    "match": match,
                    "start": start,
                    "end": end,
                    "line": line,
                }
                for pt, match, line, start, end in compact
            ]
        del compact
        yield {"file": file_path, "matches": matches}


def _worker_format_batch(
    batch: List[Tuple[str, bool]],
) -> List[Tuple[int, Any, List[str]]]:
    """Search and format a batch of files in the worker, freeing match dicts early."""
    assert _WORKER_COMPILED is not None
    out: List[Tuple[int, Any, List[str]]] = []
    for file_path, from_walk in batch:
        notices: List[str] = []
        res = _process_single_file(
            file_path, from_walk, _WORKER_COMPILED, _WORKER_CONTEXT, notices=notices
        )
        if res is None:
            if notices:
                out.append((0, None, notices))
            continue
        if "error" in res:
            out.append((1, format_file_entry(res, colored=_WORKER_COLORED), notices))
            continue
        if res["matches"]:
            formatted = format_file_entry(res, colored=_WORKER_COLORED)
            del res
            if len(formatted) >= _FORMAT_COMPRESS_MIN_BYTES:
                raw = formatted.encode("utf-8", errors="surrogateescape")
                del formatted
                out.append((2, zlib.compress(raw, 1), notices))
                del raw
            else:
                out.append((3, formatted, notices))
            continue
        if notices:
            out.append((0, None, notices))
    return out


def _yield_formatted_batch(
    batch_results: List[Tuple[int, Any, List[str]]],
) -> Iterator[Tuple[str, str]]:
    """Emit notices and yield pre-formatted CLI entries one file at a time."""
    for tag, payload, notices in batch_results:
        if notices:
            _emit_notices(notices)
        if tag == 0:
            continue
        if tag == 1:
            yield ("error", payload)
        elif tag == 2:
            yield (
                "match",
                zlib.decompress(payload).decode("utf-8", errors="surrogateescape"),
            )
        else:
            yield ("match", payload)


def _run_parallel_batches(
    path: Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]],
    compiled: CompiledSearch,
    context_lines: int,
    workers: int,
    worker_fn: Callable[[List[Tuple[str, bool]]], Any],
    unpack_fn: Callable[[Any], Iterator[Any]],
    local_file_fn: Callable[[str, bool], Iterator[Any]],
    dir_error_fn: Callable[[str, str], Any],
    colored: bool = True,
) -> Iterator[Any]:
    """
    Dispatch size-bounded batches to a lazily spawned process pool with bounded
    in-flight futures and eager head-of-queue draining.
    """
    pending_batch: List[Tuple[str, bool]] = []
    pending_bytes = 0
    deferred_first_batch: Optional[List[Tuple[str, bool]]] = None
    in_flight: Deque[concurrent.futures.Future] = deque()
    max_in_flight = workers * 2
    pool: Optional[concurrent.futures.ProcessPoolExecutor] = None
    interrupted = False

    def _submit(batch: List[Tuple[str, bool]]) -> None:
        nonlocal pool
        if pool is None:
            _ensure_resource_tracker_running()
            with _block_sigint_for_spawn():
                pool = concurrent.futures.ProcessPoolExecutor(
                    max_workers=workers,
                    initializer=_init_worker,
                    initargs=(
                        compiled.pattern_types,
                        compiled.text_pattern,
                        compiled.case_sensitive,
                        compiled.whole_word,
                        context_lines,
                        colored,
                    ),
                )
                in_flight.append(pool.submit(worker_fn, batch))
            return
        procs = getattr(pool, "_processes", None)
        if procs is None or len(procs) < workers:
            with _block_sigint_for_spawn():
                in_flight.append(pool.submit(worker_fn, batch))
        else:
            in_flight.append(pool.submit(worker_fn, batch))

    def _drain_ready() -> Iterator[Any]:
        while in_flight and in_flight[0].done():
            fut = in_flight.popleft()
            raw = fut.result()
            del fut
            yield from unpack_fn(raw)

    def _wait_for_slot() -> Iterator[Any]:
        while len(in_flight) >= max_in_flight:
            fut = in_flight.popleft()
            raw = fut.result()
            del fut
            yield from unpack_fn(raw)
        yield from _drain_ready()

    def _flush_pending() -> Iterator[Any]:
        nonlocal pending_batch, pending_bytes, deferred_first_batch
        if not pending_batch:
            return
        batch = pending_batch
        pending_batch = []
        pending_bytes = 0
        if pool is None and deferred_first_batch is None:
            # Hold the first full batch until at least one more file arrives so
            # single-file searches never pay process-pool startup cost.
            deferred_first_batch = batch
            return
        if deferred_first_batch is not None:
            _submit(deferred_first_batch)
            deferred_first_batch = None
        _submit(batch)
        yield from _wait_for_slot()

    try:
        for kind, item_path, meta, size in _iter_discovered_entries(
            path, include_size=True
        ):
            if kind == "error":
                # Flush ordered results up to this point before yielding dir error
                if pool is not None:
                    if deferred_first_batch is not None:
                        _submit(deferred_first_batch)
                        deferred_first_batch = None
                    if pending_batch:
                        _submit(pending_batch)
                        pending_batch = []
                        pending_bytes = 0
                    while in_flight:
                        fut = in_flight.popleft()
                        raw = fut.result()
                        del fut
                        yield from unpack_fn(raw)
                else:
                    if deferred_first_batch is not None:
                        for fp, fw in deferred_first_batch:
                            yield from local_file_fn(fp, fw)
                        deferred_first_batch = None
                    if pending_batch:
                        for fp, fw in pending_batch:
                            yield from local_file_fn(fp, fw)
                        pending_batch = []
                        pending_bytes = 0
                yield dir_error_fn(item_path, str(meta))
                continue

            if pending_batch and (
                len(pending_batch) >= _BATCH_SIZE
                or pending_bytes + size > _BATCH_MAX_BYTES
            ):
                yield from _flush_pending()

            pending_batch.append((item_path, bool(meta)))
            pending_bytes += size

            if len(pending_batch) >= _BATCH_SIZE or pending_bytes >= _BATCH_MAX_BYTES:
                yield from _flush_pending()

        if deferred_first_batch is not None:
            if pending_batch:
                _submit(deferred_first_batch)
                deferred_first_batch = None
                _submit(pending_batch)
                pending_batch = []
            else:
                for fp, fw in deferred_first_batch:
                    yield from local_file_fn(fp, fw)
                deferred_first_batch = None
        elif pending_batch:
            if pool is not None:
                _submit(pending_batch)
            else:
                for fp, fw in pending_batch:
                    yield from local_file_fn(fp, fw)

        while in_flight:
            fut = in_flight.popleft()
            raw = fut.result()
            del fut
            yield from unpack_fn(raw)
    except BaseException:
        interrupted = True
        raise
    finally:
        if pool is not None:
            if interrupted:
                _shutdown_pool_immediately(pool)
            else:
                pool.shutdown(wait=True)


def iter_search_files(
    path: Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]],
    pattern_type: Union[str, Sequence[str]],
    context_lines: int = 0,
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    workers: int = 1,
) -> Iterator[Dict]:
    """
    Stream search results across files, directories, or glob patterns.

    Compiles patterns once, walks directories lazily without following directory
    symlinks, skips binary/special files, and optionally parallelizes across
    worker processes when workers > 1.
    """
    if context_lines < 0:
        raise ValueError("context_lines must be >= 0")
    if workers < 1:
        raise ValueError("workers must be >= 1")

    compiled = compile_search(
        pattern_type,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
    )

    if workers == 1:
        for kind, item_path, meta, _ in _iter_discovered_entries(
            path, include_size=False
        ):
            if kind == "error":
                yield {"file": item_path, "error": str(meta)}
                continue
            res = _process_single_file(item_path, bool(meta), compiled, context_lines)
            if res is not None:
                yield res
        return

    has_context = context_lines > 0

    def _local_file(fp: str, fw: bool) -> Iterator[Dict]:
        res = _process_single_file(fp, fw, compiled, context_lines)
        if res is not None:
            yield res

    yield from _run_parallel_batches(
        path,
        compiled,
        context_lines,
        workers,
        worker_fn=_worker_search_batch,
        unpack_fn=lambda batch: _yield_packed_batch(batch, has_context),
        local_file_fn=_local_file,
        dir_error_fn=lambda p, msg: {"file": p, "error": msg},
    )


def _iter_formatted_files(
    path: Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]],
    pattern_type: Union[str, Sequence[str]],
    context_lines: int = 0,
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    workers: int = 1,
    colored: bool = True,
) -> Iterator[Tuple[str, str]]:
    """
    Stream pre-formatted CLI output entries ("match" or "error", text).

    When workers > 1, formats each file inside the worker process and frees its
    match dicts immediately so parent RSS stays small even on dense corpora.
    """
    if context_lines < 0:
        raise ValueError("context_lines must be >= 0")
    if workers < 1:
        raise ValueError("workers must be >= 1")

    compiled = compile_search(
        pattern_type,
        text_pattern=text_pattern,
        case_sensitive=case_sensitive,
        whole_word=whole_word,
    )

    def _local_file(fp: str, fw: bool) -> Iterator[Tuple[str, str]]:
        res = _process_single_file(fp, fw, compiled, context_lines)
        if res is None:
            return
        if "error" in res:
            yield ("error", format_file_entry(res, colored=colored))
        elif res["matches"]:
            yield ("match", format_file_entry(res, colored=colored))

    if workers == 1:
        for kind, item_path, meta, _ in _iter_discovered_entries(
            path, include_size=False
        ):
            if kind == "error":
                yield (
                    "error",
                    format_file_entry(
                        {"file": item_path, "error": str(meta)}, colored=colored
                    ),
                )
                continue
            yield from _local_file(item_path, bool(meta))
        return

    yield from _run_parallel_batches(
        path,
        compiled,
        context_lines,
        workers,
        worker_fn=_worker_format_batch,
        unpack_fn=_yield_formatted_batch,
        local_file_fn=_local_file,
        dir_error_fn=lambda p, msg: (
            "error",
            format_file_entry({"file": p, "error": msg}, colored=colored),
        ),
        colored=colored,
    )


def search_files(
    path: Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]],
    pattern_type: Union[str, List[str]],
    context_lines: int = 0,
    text_pattern: Optional[str] = None,
    case_sensitive: bool = False,
    whole_word: bool = False,
    workers: int = 1,
) -> List[Dict]:
    """
    Search multiple files or directories for patterns of the specified type(s).

    Args:
        path: File path, directory path, wildcard pattern, or sequence of paths
        pattern_type: Type(s) of patterns to search for
        context_lines: Number of lines to include before and after each match
        text_pattern: Optional text to search for (for regular text search)
        case_sensitive: Whether text search should be case-sensitive
        whole_word: Whether to match whole words only for text search
        workers: Number of worker processes (default: 1)

    Returns:
        A list of dictionaries, one per file, containing file path and matches
    """
    return list(
        iter_search_files(
            path,
            pattern_type,
            context_lines=context_lines,
            text_pattern=text_pattern,
            case_sensitive=case_sensitive,
            whole_word=whole_word,
            workers=workers,
        )
    )
