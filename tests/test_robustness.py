import os
import random
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from pattern_seek import core
from pattern_seek.cli import main
from pattern_seek.core import iter_search_files, search_file, search_files
from pattern_seek.patterns import find_pattern_matches


def test_empty_and_whitespace_files(tmp_path: Path):
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert search_file(empty, "email") == []
    assert (
        search_file(empty, ["email", "guid", "date", "url", "ip"], context_lines=2)
        == []
    )

    ws = tmp_path / "ws.txt"
    ws.write_text("\n\n   \n", encoding="utf-8")
    assert search_file(ws, "email", context_lines=1) == []


def test_no_trailing_newline_and_context(tmp_path: Path):
    single = tmp_path / "single.txt"
    single.write_bytes(b"contact user@example.com")
    matches = search_file(single, "email", context_lines=1)
    assert len(matches) == 1
    assert matches[0]["line"] == 1
    assert matches[0]["match"] == "user@example.com"
    assert matches[0]["context_before"] == []
    assert matches[0]["context_after"] == []

    multi = tmp_path / "multi.txt"
    multi.write_bytes(b"line one\ncontact user@example.com")
    matches = search_file(multi, "email", context_lines=1)
    assert len(matches) == 1
    assert matches[0]["line"] == 2
    assert matches[0]["context_before"] == ["line one"]
    assert matches[0]["context_after"] == []


def test_crlf_and_mac_cr_line_endings(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 64)
    crlf = tmp_path / "windows.txt"
    crlf.write_bytes(
        (("a" * 60) + "\r\nContact user@example.com\r\n" + ("b" * 70) + "\r\n").encode(
            "utf-8"
        )
    )
    matches = search_file(crlf, "email", context_lines=1)
    assert len(matches) == 1
    assert matches[0]["line"] == 2
    assert matches[0]["context_line"] == "Contact user@example.com"
    assert matches[0]["context_before"] == ["a" * 60]
    assert matches[0]["context_after"] == ["b" * 70]

    cr = tmp_path / "classic_mac.txt"
    cr.write_bytes(b"first line\ruser@example.com\rthird line")
    matches = search_file(cr, "email", context_lines=1)
    assert len(matches) == 1
    assert matches[0]["line"] == 2
    assert matches[0]["context_before"] == ["first line"]
    assert matches[0]["context_after"] == ["third line"]


def test_universal_newlines_consistent_across_chunk_and_encoding_paths(
    tmp_path: Path, monkeypatch
):
    prog = b"".join(b"\rDownloading %d%%" % i for i in range(100)) * 60
    cr_20k = b"".join(b"line %d\r" % i for i in range(20000))
    cases = [
        ("progress_lf", b"start\n" + prog + b"\nfoo@example.com\n", 6003, 0),
        (
            "progress_lf_small",
            b"start\n" + prog[:5000] + b"\nfoo@example.com\n",
            318,
            0,
        ),
        (
            "stray_cr_long",
            b"a\n" + (b"x" * 70000) + b"\r" + (b"y" * 70000) + b"\nfoo@example.com\n",
            4,
            0,
        ),
        (
            "stray_cr_short",
            b"a\n" + (b"x" * 700) + b"\r" + (b"y" * 700) + b"\nfoo@example.com\n",
            4,
            0,
        ),
        ("last_line_cr", b"a\nb\nx\rfoo@example.com", 4, 0),
        ("last_line_cr_nl", b"a\nb\nx\rfoo@example.com\n", 4, 0),
        ("cr_then_one_lf", cr_20k + b"z\nfoo@example.com\r", 20002, 0),
        ("cr_small_one_lf", b"l1\rl2\rl3\nfoo@example.com\r", 4, 0),
        ("crlf_one_cr", b"l1\r\nl2\rl3\r\nfoo@example.com\r\n", 4, 0),
        ("double_cr_before_lf", b"l1\r\r\nfoo@example.com\n", 3, 0),
    ]
    for name, data, exp_line, exp_start in cases:
        p = tmp_path / name
        p.write_bytes(data)
        got = search_file(p, "email")
        exp = find_pattern_matches(data.decode("utf-8"), "email")
        assert got == exp, f"{name}: {got} != {exp}"
        assert len(got) == 1
        assert (got[0]["line"], got[0]["start"]) == (exp_line, exp_start)

    # Split CRLF across tiny chunk and window boundaries in both UTF-8 and UTF-16
    monkeypatch.setattr(core, "_CHUNK_BYTES", 16)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 64)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 16)
    for pad in range(10, 22):
        text = (
            ("a" * pad)
            + "\r\n"
            + ("b" * 15)
            + "\r\n"
            + "mid@example.com\r\n"
            + ("c" * 63)
            + "\r\n"
            + "foo@example.com\r\n"
        )
        for enc in ("utf-8", "utf-16"):
            p = tmp_path / f"split_crlf_{enc}_{pad}.txt"
            p.write_bytes(text.encode(enc))
            got = search_file(p, "email", context_lines=1)
            assert len(got) == 2, f"{enc} pad={pad}"
            assert (got[0]["line"], got[0]["start"]) == (3, 0)
            assert got[0]["context_before"] == ["b" * 15]
            assert (got[1]["line"], got[1]["start"]) == (5, 0)
            assert got[1]["context_before"][0].startswith("c" * 63)

    # Non-CR/LF control and Unicode separators are not treated as line breaks
    # across find_pattern_matches, UTF-8 search_file, and UTF-16 search_file.
    ctrl_text = "a\x0bb\x0cc\u2028d\nfoo@example.com\n"
    exp_ctrl = find_pattern_matches(ctrl_text, "email")
    assert len(exp_ctrl) == 1 and exp_ctrl[0]["line"] == 2
    for enc in ("utf-8", "utf-16"):
        p = tmp_path / f"ctrl_sep_{enc}.txt"
        p.write_bytes(ctrl_text.encode(enc))
        assert search_file(p, "email") == exp_ctrl


@pytest.mark.parametrize(
    "name,payload",
    [
        ("utf8_bom.txt", "user@example.com\n".encode("utf-8-sig")),
        ("utf16_le_bom.txt", "Hello user@example.com\nSecond\n".encode("utf-16")),
        (
            "utf16_be_bom.txt",
            b"\xfe\xff" + "Hello user@example.com\nSecond\n".encode("utf-16-be"),
        ),
        ("utf16_le_nobom.txt", "Hello user@example.com\nSecond\n".encode("utf-16-le")),
        ("utf16_be_nobom.txt", "Hello user@example.com\nSecond\n".encode("utf-16-be")),
        ("utf32_le_bom.txt", "Hello user@example.com\n".encode("utf-32")),
        (
            "utf32_be_bom.txt",
            b"\x00\x00\xfe\xff" + "Hello user@example.com\n".encode("utf-32-be"),
        ),
        (
            "latin1.txt",
            "Contact caf\xe9 r\xe9sum\xe9 user@example.com\n".encode("latin-1"),
        ),
        (
            "invalid_utf8.txt",
            b"Header \xe6\x97\xa5\xe6\x9c\xac\xe8\xaa\x9e \xff\xfe user@example.com\n",
        ),
    ],
)
def test_varied_and_corrupt_encodings(tmp_path: Path, name: str, payload: bytes):
    path = tmp_path / name
    path.write_bytes(payload)
    matches = search_file(path, "email", context_lines=1)
    assert len(matches) == 1
    assert matches[0]["match"] == "user@example.com"
    assert matches[0]["line"] == 1
    assert "\ufeff" not in matches[0]["context_line"]


def test_utf8_multibyte_split_at_sample_boundary(tmp_path: Path):
    for pad in range(core._SAMPLE_BYTES - 3, core._SAMPLE_BYTES + 2):
        path = tmp_path / f"split_{pad}.txt"
        path.write_bytes((b"a" * pad) + "日本語\nuser@example.com\n".encode("utf-8"))
        matches = search_file(path, "email")
        assert len(matches) == 1
        assert matches[0]["line"] == 2
        assert matches[0]["match"] == "user@example.com"


def test_binary_files_are_skipped(tmp_path: Path):
    png = tmp_path / "image.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR user@example.com \x00\xff")
    assert search_file(png, "email") == []

    # Binary PDF with NUL bytes in the initial 8 KiB detection sample
    pdf_bin = tmp_path / "doc.pdf"
    pdf_bin.write_bytes(
        b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
        + (b"1 0 obj\n<< /Length 64 >>\nstream\n\x00\x01\x02user@example.com\x00\n")
    )
    assert search_file(pdf_bin, "email") == []

    # High-control-byte non-UTF-8 binary without NUL bytes
    ctrl_bin = tmp_path / "ctrl.bin"
    ctrl_bin.write_bytes(
        (b"\x01\x02\x03\x04\x05\x06\x07\x08\xff" * 200) + b"user@example.com"
    )
    assert search_file(ctrl_bin, "email") == []


def test_stray_nul_after_sample_preserves_matches(tmp_path: Path):
    lines = [f"line {i} user{i}@example.com\n" for i in range(10000)]
    body = "".join(lines).encode("utf-8")

    # Stray NUL inside the first 64 KiB chunk (after the 8 KiB detection sample)
    nul_30k = tmp_path / "nul_30k.log"
    nul_30k.write_bytes(body[:30000] + b"\x00" + body[30000:])
    matches_30k = search_file(nul_30k, "email")
    assert len(matches_30k) == 10000

    # Stray NUL well past the first 64 KiB chunk
    nul_200k = tmp_path / "nul_200k.log"
    nul_200k.write_bytes(body[:200000] + b"\x00" + body[200000:])
    matches_200k = search_file(nul_200k, "email")
    assert len(matches_200k) == 10000
    assert matches_200k[0]["match"] == "user0@example.com"
    assert matches_200k[-1]["match"] == "user9999@example.com"


def test_late_latin1_fallback_and_stderr_notice(tmp_path: Path, capsys):
    lat = tmp_path / "latin1_late.txt"
    lat.write_bytes(
        ("ascii line\n" * 1000 + "café au lait josé@example.com\n").encode("latin-1")
    )

    ci_matches = search_file(lat, "text", text_pattern="café", case_sensitive=False)
    assert len(ci_matches) == 1
    assert ci_matches[0]["line"] == 1001
    assert ci_matches[0]["match"] == "café"
    err = capsys.readouterr().err
    assert "latin-1" in err and str(lat) in err

    cs_matches = search_file(lat, "text", text_pattern="café", case_sensitive=True)
    assert len(cs_matches) == 1
    assert cs_matches[0]["line"] == 1001
    assert cs_matches[0]["match"] == "café"
    err_cs = capsys.readouterr().err
    assert "latin-1" in err_cs


def test_bomless_utf16_cjk_and_low_zero_codepoints(tmp_path: Path):
    for name, text in (
        ("cjk.txt", "hello一 john@example.com\n" * 50),
        ("ideographic_space.txt", "hello\u3000 john@example.com\n" * 50),
        ("latin_ext_a.txt", "helloĀ john@example.com\n" * 50),
    ):
        for enc in ("utf-16-le", "utf-16-be"):
            path = tmp_path / f"{enc}_{name}"
            path.write_bytes(text.encode(enc))
            matches = search_file(path, "email")
            assert len(matches) == 50, f"Failed for {enc} {name}"
            assert matches[0]["match"] == "john@example.com"


def test_binary_skip_prints_stderr_notice(tmp_path: Path, capsys):
    png = tmp_path / "img.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR user@example.com \x00\xff")
    assert search_file(png, "email") == []
    err = capsys.readouterr().err
    assert "Skipping binary file" in err
    assert str(png) in err

    # Also verify notice via iter_search_files (workers=1 and workers=2)
    for i in range(140):
        (tmp_path / f"t_{i:03d}.txt").write_text("plain line\n", encoding="utf-8")
    for w in (1, 2):
        list(iter_search_files(tmp_path, "email", workers=w))
        w_err = capsys.readouterr().err
        assert "Skipping binary file" in w_err
        assert str(png) in w_err


def test_very_long_lines_windowing_utf8_and_utf16(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 128)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 1024)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 384)

    for enc in ("utf-8", "utf-16"):
        for offset in (10, 620, 820, 1010, 1025, 1400):
            long_line = ("x" * offset) + " bob@example.com " + ("y" * (1600 - offset))
            content = f"header\n{long_line}\nfooter\n"
            path = tmp_path / f"mega_{enc}_{offset}.txt"
            path.write_bytes(content.encode(enc))
            got = search_file(path, "email", context_lines=0)
            exp = find_pattern_matches(content, "email")
            assert got == exp, f"Mismatch for {enc} at offset {offset}"

    # 4-byte emoji mega-line straddling the cut boundary
    emoji_line = ("🚀" * 220) + " bob@example.com " + ("🚀" * 220)
    content = f"head\n{emoji_line}\ntail\n"
    emoji_path = tmp_path / "emoji_mega.txt"
    emoji_path.write_bytes(content.encode("utf-8"))
    assert search_file(emoji_path, "email") == find_pattern_matches(content, "email")


def test_dense_chunk_fast_path_matches_in_memory_parity(tmp_path: Path):
    # > _DENSE_SPAN_LIMIT matching lines in a single chunk with CRLF and LF
    lines = [
        f"row {i} user{i}@example.com 10.1.{i % 255}.{(i * 7) % 255} "
        f"2026-12-{(i % 28) + 1:02d} https://example.com/{i}\n"
        for i in range(200)
    ]
    for name, eol in (("dense_lf.txt", "\n"), ("dense_crlf.txt", "\r\n")):
        content = eol.join(ln.rstrip("\n") for ln in lines) + eol
        path = tmp_path / name
        path.write_bytes(content.encode("utf-8"))
        for pts in (
            ["email"],
            ["email", "guid", "date", "url", "ip"],
            ["ip", "email", "date"],
        ):
            for ctx in (0, 2):
                got = search_file(path, pts, context_lines=ctx)
                exp = find_pattern_matches(content, pts)
                if ctx > 0:
                    ref_lines = content.splitlines()
                    for m in exp:
                        li = m["line"] - 1
                        m["context_line"] = ref_lines[li]
                        m["context_before"] = ref_lines[max(0, li - ctx) : li]
                        m["context_after"] = ref_lines[
                            li + 1 : min(len(ref_lines), li + ctx + 1)
                        ]
                assert got == exp, f"Mismatch for {name} {pts} ctx={ctx}"


def test_cr_only_file_exceeding_max_line_bytes(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 128)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 512)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 128)

    lines = [f"row {i} user{i}@example.com" for i in range(60)]
    payload = ("\r".join(lines) + "\r").encode("utf-8")
    assert len(payload) > core._MAX_LINE_BYTES
    path = tmp_path / "big_cr.txt"
    path.write_bytes(payload)

    got = search_file(path, "email", context_lines=1)
    assert len(got) == 60
    assert [m["line"] for m in got] == list(range(1, 61))
    assert got[0]["start"] == len("row 0 ")
    assert got[1]["context_before"] == ["row 0 user0@example.com"]
    assert got[1]["context_line"] == "row 1 user1@example.com"
    assert got[1]["context_after"] == ["row 2 user2@example.com"]
    assert got[-1]["context_after"] == []


def test_long_matches_crossing_window_cut_utf8_and_utf16(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 256)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 2048)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 256)

    # Match longer than overlap crossing window boundary in UTF-8 and UTF-16
    long_url = "https://example.com/" + ("a" * 600)
    long_email = ("b" * 500) + "@example.com"
    long_text = "Q" * 500

    for enc in ("utf-8", "utf-16"):
        unit = 1 if enc == "utf-8" else 2
        cut = (core._MAX_LINE_BYTES // unit) - (core._LINE_OVERLAP_BYTES // unit)
        for token, ptype, tp in (
            (long_url, "url", None),
            (long_email, "email", None),
            (long_text, "text", long_text),
        ):
            pre = "x " * ((cut - 100) // 2)
            line = f"{pre} {token} " + ("y " * 800)
            content = f"head\n{line}\ntail\n"
            path = tmp_path / f"long_{enc}_{ptype}.txt"
            path.write_bytes(content.encode(enc))
            got = search_file(
                path, ptype, text_pattern=tp, case_sensitive=(tp is not None)
            )
            exp = find_pattern_matches(
                content, ptype, text_pattern=tp, case_sensitive=(tp is not None)
            )
            assert got == exp, f"Failed for {enc} {ptype}"

    # Match longer than the entire window must still terminate (forward progress)
    giant_url = "https://example.com/" + ("z" * 4000)
    giant_path = tmp_path / "giant_url.txt"
    giant_path.write_text(f"{giant_url}\n", encoding="utf-8")
    search_file(giant_path, "url")


def test_window_restart_preserves_lookbehind_context_utf8_and_utf16(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 256)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 2048)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 256)

    cases = [
        (
            "url_lb16",
            "Xwww.example.org/",
            "https://other.com/" + ("p" * 600),
            ["url"],
        ),
        (
            "url_lb_long",
            "Xwww.a12345678901234567890123456.org/",
            "https://other.com/" + ("p" * 600),
            ["url"],
        ),
        (
            "ip_lb",
            "1.2.3.4.5.6.7.8.",
            "9.10.11.12 https://other.com/" + ("p" * 600),
            ["url", "ip"],
        ),
        (
            "date_lb",
            "1234567890123456",
            "2023-01-15 https://other.com/" + ("p" * 600),
            ["url", "date"],
        ),
        (
            "guid_lb",
            "0123456789abcdef",
            "0123456789abcdef0123456789abcdef https://other.com/" + ("p" * 600),
            ["url", "guid"],
        ),
    ]

    for enc in ("utf-8", "utf-16"):
        win_chars = (
            core._MAX_LINE_BYTES if enc == "utf-8" else core._MAX_LINE_BYTES // 2
        )
        mpos = win_chars - 450
        for name, pre, payload, types in cases:
            pad = ("y " * ((mpos - len(pre)) // 2 + 1))[: mpos - len(pre)]
            line = pad + pre + payload + " " + ("z " * 600)
            content = line + "\nend\n"
            path = tmp_path / f"{name}_{enc}.txt"
            path.write_bytes(content.encode(enc))
            got = search_file(path, types)
            exp = find_pattern_matches(content, types)
            assert got == exp, f"Mismatch for {name} ({enc})"

    # Multibyte UTF-8 emojis immediately before the lookbehind boundary
    emoji_pre = ("😀" * 350) + "Xwww.example.org/"
    emoji_line = emoji_pre + "https://other.com/" + ("p" * 700) + " " + ("😀" * 300)
    emoji_content = emoji_line + "\nend\n"
    emoji_path = tmp_path / "url_lb_emoji.txt"
    emoji_path.write_bytes(emoji_content.encode("utf-8"))
    assert search_file(emoji_path, ["url"]) == find_pattern_matches(
        emoji_content, ["url"]
    )

    # Repeating overlapping literal match phase must stay aligned across cuts
    rep_content = ("a" * 5000) + "\n"
    rep_path = tmp_path / "repeat_aa.txt"
    rep_path.write_text(rep_content, encoding="utf-8")
    assert search_file(rep_path, "text", text_pattern="aa") == find_pattern_matches(
        rep_content, "text", text_pattern="aa"
    )

    # Discarded straddling match that shrinks on the next window (e.g., IPv6
    # zone backtracking once a trailing ':' becomes visible past the window)
    for enc in ("utf-8", "utf-16", "utf-32"):
        win_chars = (
            core._MAX_LINE_BYTES if enc == "utf-8" else core._MAX_LINE_BYTES // 2
        )
        lead = "a " * ((win_chars - 300) // 2)
        shrink_line = (
            lead + "fe80::1%eth0-aa-" + ("x" * 600) + ": " + ("b " * 400) + "\n"
        )
        p = tmp_path / f"shrink_zone_{enc}.txt"
        p.write_bytes(shrink_line.encode(enc))
        assert search_file(p, ["ip"]) == find_pattern_matches(
            shrink_line, ["ip"]
        ), f"Shrinking zone match failed for {enc}"


def test_long_line_context_after_and_length_cap(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 256)
    monkeypatch.setattr(core, "_MAX_LINE_BYTES", 2048)
    monkeypatch.setattr(core, "_LINE_OVERLAP_BYTES", 256)

    for enc in ("utf-8", "utf-16"):
        mega = "a@b.io " + ("x " * 2500) + "z@y.io"
        content = f"before1\nbefore2\n{mega}\nafter1\nafter2\n"
        path = tmp_path / f"ctx_{enc}.txt"
        path.write_bytes(content.encode(enc))

        got = search_file(path, "email", context_lines=2)
        assert [m["match"] for m in got] == ["a@b.io", "z@y.io"]
        for m in got:
            assert m["line"] == 3
            assert m["context_before"] == ["before1", "before2"]
            assert m["context_after"] == ["after1", "after2"]
            assert len(m["context_line"]) < 1000
            assert m["match"] in m["context_line"]

        # Matches on lines adjacent to a mega-line also get bounded context
        content_adj = f"lead@example.com\n{mega}\ntrail@example.com\n"
        adj_path = tmp_path / f"ctx_adj_{enc}.txt"
        adj_path.write_bytes(content_adj.encode(enc))
        adj = search_file(adj_path, "email", context_lines=2)
        lead_match = adj[0]
        trail_match = adj[-1]
        assert lead_match["match"] == "lead@example.com"
        assert len(lead_match["context_after"]) == 2
        assert lead_match["context_after"][1] == "trail@example.com"
        assert (
            len(lead_match["context_after"][0]) <= core._WINDOW_CONTEXT_HEAD_CHARS + 3
        )
        assert trail_match["match"] == "trail@example.com"
        assert len(trail_match["context_before"]) == 2
        assert trail_match["context_before"][0] == "lead@example.com"
        assert trail_match["context_before"][1].startswith("a@b.io ")

    # Multibyte UTF-8 characters crossing the end of a window must not emit
    # stray replacement characters in context snippets or adjacent context lines.
    utf8_mega = ("a" * 2046) + "日本語 " + ("x" * 600) + " end@example.com"
    utf8_path = tmp_path / "ctx_utf8_split.txt"
    utf8_path.write_bytes(
        f"lead@example.com\n{utf8_mega}\ntrail@example.com\n".encode()
    )
    res = search_file(utf8_path, "email", context_lines=1)
    assert len(res) == 3
    assert "\ufffd" not in res[0]["context_after"][0]
    assert "\ufffd" not in res[1]["context_line"]
    assert "\ufffd" not in res[2]["context_before"][0]


def test_streaming_matches_reference_in_memory_parity(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(core, "_CHUNK_BYTES", 128)
    tokens = [
        "plain words",
        "alice@example.com",
        "550e8400-e29b-41d4-a716-446655440000",
        "2026-12-14",
        "https://example.com/a?x=1",
        "192.168.1.1",
        "fe80::1%eth0",
        "café Python c++",
    ]
    rng = random.Random(12345)
    for idx in range(40):
        eol = "\r\n" if idx % 2 else "\n"
        lines = [
            " ".join(rng.choices(tokens, k=rng.randint(0, 5)))
            for _ in range(rng.randint(1, 25))
        ]
        content = eol.join(lines) + (eol if idx % 3 else "")
        enc = ["utf-8", "utf-8-sig", "utf-16"][idx % 3]
        path = tmp_path / f"parity_{idx}.txt"
        path.write_bytes(content.encode(enc))

        pt = [
            "email",
            "ip",
            ["email", "guid", "date", "url", "ip"],
            "text",
            ["email", "text"],
        ][idx % 5]
        ctx = idx % 3
        tp = "café" if idx % 2 else "python"
        cs = bool(idx % 4 == 0)
        ww = bool(idx % 3 == 0)
        got = search_file(
            path,
            pt,
            context_lines=ctx,
            text_pattern=tp,
            case_sensitive=cs,
            whole_word=ww,
        )
        exp = find_pattern_matches(
            content, pt, text_pattern=tp, case_sensitive=cs, whole_word=ww
        )
        if ctx > 0:
            ref_lines = content.splitlines()
            for m in exp:
                li = m["line"] - 1
                m["context_line"] = ref_lines[li]
                m["context_before"] = ref_lines[max(0, li - ctx) : li]
                m["context_after"] = ref_lines[
                    li + 1 : min(len(ref_lines), li + ctx + 1)
                ]
        assert got == exp


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFO / device test")
def test_fifo_and_device_do_not_hang(tmp_path: Path):
    fifo = tmp_path / "pipe.fifo"
    os.mkfifo(fifo)
    regular = tmp_path / "ok.txt"
    regular.write_text("user@example.com\n", encoding="utf-8")

    # Directory walk skips FIFOs without hanging and finds regular files
    results = search_files(tmp_path, "email")
    assert len(results) == 1
    assert results[0]["file"] == str(regular)
    assert len(results[0]["matches"]) == 1

    # Direct search_file on FIFO raises ValueError immediately without hanging
    with pytest.raises(ValueError, match="Not a regular file"):
        search_file(fifo, "email")

    # Direct CLI invocation on FIFO reports error and exits 1 without hanging
    cli_res = CliRunner().invoke(main, ["--no-color", str(fifo)])
    assert cli_res.exit_code == 1
    assert "Not a regular file" in cli_res.output

    # Character device (/dev/null) is rejected immediately
    if os.path.exists("/dev/null"):
        with pytest.raises(ValueError, match="Not a regular file"):
            search_file("/dev/null", "email")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
def test_symlink_loops_and_broken_symlinks(tmp_path: Path):
    sub_a = tmp_path / "a"
    sub_b = tmp_path / "b"
    sub_a.mkdir()
    sub_b.mkdir()
    real = sub_a / "real.txt"
    real.write_text("user@example.com\n", encoding="utf-8")

    # Ancestor loop, mutual loop, self loop, broken link, file link, FIFO link
    os.symlink(tmp_path, sub_a / "loop_root")
    os.symlink(sub_b, sub_a / "to_b")
    os.symlink(sub_a, sub_b / "to_a")
    self_link = sub_a / "self_loop"
    os.symlink(self_link, self_link)
    broken = sub_a / "broken.txt"
    os.symlink(tmp_path / "does_not_exist.txt", broken)
    file_link = sub_b / "alias.txt"
    os.symlink(real, file_link)
    fifo = tmp_path / "pipe.fifo"
    os.mkfifo(fifo)
    os.symlink(fifo, sub_b / "link_to_fifo")

    results = search_files(tmp_path, "email")
    found_files = {r["file"] for r in results}
    assert str(real) in found_files
    assert str(file_link) in found_files
    assert str(broken) not in found_files
    assert str(self_link) not in found_files

    # Direct CLI on broken symlink and self-loop reports error cleanly
    broken_res = CliRunner().invoke(main, ["--no-color", str(broken)])
    assert broken_res.exit_code == 1
    assert "Broken symlink" in broken_res.output

    loop_res = CliRunner().invoke(main, ["--no-color", str(self_link)])
    assert loop_res.exit_code == 1
    assert "Error processing" in loop_res.output


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="Requires non-root POSIX permissions",
)
def test_permission_denied_dirs_and_files(tmp_path: Path):
    readable = tmp_path / "readable.txt"
    readable.write_text("ok@example.com\n", encoding="utf-8")
    locked_file = tmp_path / "locked.txt"
    locked_file.write_text("secret@example.com\n", encoding="utf-8")
    locked_dir = tmp_path / "locked_dir"
    locked_dir.mkdir()
    inside_locked = locked_dir / "hidden.txt"
    inside_locked.write_text("hidden@example.com\n", encoding="utf-8")

    os.chmod(locked_file, 0)
    os.chmod(locked_dir, 0)
    try:
        results = search_files(tmp_path, "email")
        by_file = {r["file"]: r for r in results}
        assert len(by_file[str(readable)]["matches"]) == 1
        assert "error" in by_file[str(locked_file)]
        assert "error" in by_file[str(locked_dir)]

        # Unreadable top-level directory reports error, not "No matches found."
        res_dir = CliRunner().invoke(main, ["--no-color", str(locked_dir)])
        assert res_dir.exit_code == 1
        assert "Error:" in res_dir.output
        assert "No matches found." not in res_dir.output

        # File inside unreadable parent dir reports permission error, not Path not found
        res_inside = CliRunner().invoke(main, ["--no-color", str(inside_locked)])
        assert res_inside.exit_code == 1
        assert "Path not found" not in res_inside.output
        assert "Error processing" in res_inside.output
    finally:
        os.chmod(locked_dir, stat.S_IRWXU)
        os.chmod(locked_file, stat.S_IRUSR | stat.S_IWUSR)


def test_file_deleted_mid_walk(tmp_path: Path, monkeypatch):
    vanishing = tmp_path / "a_vanish.txt"
    vanishing.write_text("gone@example.com\n", encoding="utf-8")
    staying = tmp_path / "b_stay.txt"
    staying.write_text("stay@example.com\n", encoding="utf-8")

    real_search = core._search_file_compiled

    def flaky_search(file_path, compiled, context_lines=0):
        if os.fspath(file_path) == str(vanishing) and vanishing.exists():
            vanishing.unlink()
        return real_search(file_path, compiled, context_lines=context_lines)

    monkeypatch.setattr(core, "_search_file_compiled", flaky_search)
    results = search_files(tmp_path, "email")
    assert len(results) == 1
    assert results[0]["file"] == str(staying)
    assert results[0]["matches"][0]["match"] == "stay@example.com"


def test_globs_match_directories_and_recursive_wildcards(tmp_path: Path):
    nested = tmp_path / "sub" / "deep"
    nested.mkdir(parents=True)
    f1 = tmp_path / "top.txt"
    f1.write_text("top@example.com\n", encoding="utf-8")
    f2 = nested / "leaf.txt"
    f2.write_text("leaf@example.com\n", encoding="utf-8")

    # Wildcard '*' matches both files and directories (critical on Windows)
    star_results = search_files(str(tmp_path / "*"), "email")
    found = {r["file"] for r in star_results}
    assert str(f1) in found
    assert str(f2) in found

    # Recursive '**' glob
    rec_results = search_files(str(tmp_path / "**" / "*.txt"), "email")
    rec_found = {r["file"] for r in rec_results}
    assert rec_found == {str(f1), str(f2)}


def test_parallel_workers_matches_single_worker(tmp_path: Path):
    # Create > _BATCH_SIZE files so ProcessPoolExecutor actually spawns workers
    for i in range(150):
        p = tmp_path / f"file_{i:03d}.txt"
        if i % 30 == 0:
            p.write_text(f"Contact user{i}@example.com\n", encoding="utf-8")
        else:
            p.write_text(f"Ordinary log line {i}\n", encoding="utf-8")

    seq = search_files(tmp_path, "email", context_lines=1, workers=1)
    par = search_files(tmp_path, "email", context_lines=1, workers=2)
    assert par == seq
    assert sum(len(r["matches"]) for r in par) == 5

    # CLI -j 2 and invalid -j 0
    runner = CliRunner()
    res = runner.invoke(main, ["--no-color", "-j", "2", "-p", "email", str(tmp_path)])
    assert res.exit_code == 0
    assert "user0@example.com" in res.output
    assert "No matches found" not in res.output

    bad_j = runner.invoke(main, ["-j", "0", str(tmp_path)])
    assert bad_j.exit_code == 2


def test_parallel_size_based_batching_and_cli_parity(tmp_path: Path, monkeypatch):
    import concurrent.futures

    # 4 files > 4 MiB each: count is < _BATCH_SIZE (32), so only size-based
    # batching puts each big file in its own 1-file batch for parallel workers.
    big_dir = tmp_path / "big_only"
    big_dir.mkdir()
    pad = ("ordinary log line without matches\n" * 130000).encode("utf-8")
    assert len(pad) > 4 * 1024 * 1024
    for i in range(4):
        (big_dir / f"big_{i}.log").write_bytes(
            pad + f"contact user{i}@example.com\n".encode("utf-8")
        )

    submitted_batches = []
    real_submit = concurrent.futures.ProcessPoolExecutor.submit

    def spy_submit(self, fn, batch, *args, **kwargs):
        submitted_batches.append(list(batch))
        return real_submit(self, fn, batch, *args, **kwargs)

    monkeypatch.setattr(concurrent.futures.ProcessPoolExecutor, "submit", spy_submit)

    seq = search_files(big_dir, "email", context_lines=1, workers=1)
    par = search_files(big_dir, "email", context_lines=1, workers=2)
    assert par == seq
    assert len(submitted_batches) == 4
    assert all(len(b) == 1 for b in submitted_batches)

    # A single large file should not spawn a worker pool at all.
    submitted_batches.clear()
    single_res = search_files(big_dir / "big_0.log", "email", workers=4)
    assert len(single_res) == 1 and len(single_res[0]["matches"]) == 1
    assert submitted_batches == []

    # CLI -j 1 and -j 2 output must be identical across colored and plain modes,
    # including context lines and binary-skip notices.
    mix_dir = tmp_path / "mix"
    mix_dir.mkdir()
    (mix_dir / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00IHDR\x00")
    for i in range(4):
        (mix_dir / f"m_{i}.log").write_bytes(
            pad + f"before\ncontact mix{i}@example.com\nafter\n".encode("utf-8")
        )
    runner = CliRunner()
    for extra in (["--no-color"], []):
        r1 = runner.invoke(
            main, [*extra, "-p", "email", "-C", "1", "-j", "1", str(mix_dir)]
        )
        r2 = runner.invoke(
            main, [*extra, "-p", "email", "-C", "1", "-j", "2", str(mix_dir)]
        )
        assert r1.exit_code == 0 and r2.exit_code == 0
        assert r2.output == r1.output


def test_cli_no_matches(tmp_path: Path):
    empty = tmp_path / "plain.txt"
    empty.write_text("nothing here\n", encoding="utf-8")
    res = CliRunner().invoke(main, ["--no-color", "-p", "email", str(empty)])
    assert res.exit_code == 1
    assert "No matches found." in res.output


def _subprocess_env() -> dict:
    env = os.environ.copy()
    src_dir = Path(__file__).resolve().parents[1] / "src"
    if src_dir.is_dir():
        prev = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{prev}" if prev else str(src_dir)
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe / SIGPIPE semantics")
def test_cli_broken_pipe_exits_quietly(tmp_path: Path):
    # Create multiple files with enough output to exceed the pipe buffer
    files = []
    block = "".join(f"line {i} user{i}@example.com\n" for i in range(400))
    for idx in range(5):
        p = tmp_path / f"f{idx}.txt"
        p.write_text(block, encoding="utf-8")
        files.append(str(p))

    proc = subprocess.Popen(
        [sys.executable, "-m", "pattern_seek.cli", "--no-color", "-p", "email", *files],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_subprocess_env(),
    )
    assert proc.stdout is not None
    # Read a single line then close the reader end to trigger BrokenPipeError
    first_line = proc.stdout.readline()
    assert first_line
    proc.stdout.close()
    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    rc = proc.wait(timeout=15)
    assert rc == 0
    assert "Broken pipe" not in err
    assert "Error processing" not in err
    assert err == ""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGINT process group test")
def test_cli_sigint_with_workers_exits_promptly(tmp_path: Path):
    # Enough files (> _BATCH_SIZE) with dense content so workers stay busy
    payload = "".join(
        f"line {i} user{i}@example.com 10.0.{i % 255}.1 2026-12-14\n"
        for i in range(1500)
    )
    for idx in range(260):
        (tmp_path / f"log_{idx:03d}.txt").write_text(payload, encoding="utf-8")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pattern_seek.cli",
            "--no-color",
            "-p",
            "all",
            "-C",
            "2",
            "-j",
            "2",
            str(tmp_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=_subprocess_env(),
        # A shell starts background jobs (and nohup, commands) with SIGINT ignored,
        # and children inherit that; give the CLI the default handler a terminal would.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    assert proc.stdout is not None
    # Wait until the first batch emits output so the worker pool is definitely active
    first_chunk = proc.stdout.readline()
    assert first_chunk
    t0 = time.monotonic()
    os.killpg(proc.pid, signal.SIGINT)
    try:
        _, err_bytes = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        pytest.fail("pattern-seek -j 2 did not exit promptly after SIGINT")
    elapsed = time.monotonic() - t0
    assert proc.returncode == 130
    assert elapsed < 3.0, f"Took {elapsed:.2f}s to exit after SIGINT"
    assert err_bytes == b""


def test_shutdown_pool_immediately_does_not_close_call_queue_while_manager_runs():
    import multiprocessing
    import threading

    ctx = multiprocessing.get_context("spawn")
    call_queue = ctx.Queue()
    started = threading.Event()
    proceed = threading.Event()
    mgr_errors = []

    def fake_manager():
        started.set()
        proceed.wait(timeout=2.0)
        # Simulates _ExecutorManagerThread.terminate_broken -> shutdown_workers
        try:
            call_queue.put_nowait(None)
        except Exception as exc:
            mgr_errors.append(exc)
        finally:
            call_queue.close()
            call_queue.join_thread()

    mgr = threading.Thread(target=fake_manager)
    mgr.start()
    assert started.wait(timeout=2.0)

    class _FakePool:
        def __init__(self):
            self._processes = {}
            self._executor_manager_thread = mgr
            self._result_queue = None
            self._call_queue = call_queue

        def shutdown(self, wait=True, *, cancel_futures=False):
            # Allow fake_manager to run slightly after shutdown_pool starts
            threading.Timer(0.05, proceed.set).start()

    core._shutdown_pool_immediately(_FakePool())
    assert not mgr.is_alive()
    assert mgr_errors == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGINT masking test")
def test_parallel_worker_spawn_masks_sigint_and_restores(tmp_path: Path, monkeypatch):
    import concurrent.futures

    for i in range(40):
        (tmp_path / f"f_{i:02d}.txt").write_text(
            f"line {i} u{i}@example.com\n", encoding="utf-8"
        )

    observed_blocked = []
    real_submit = concurrent.futures.ProcessPoolExecutor.submit

    def spy_submit(self, fn, *args, **kwargs):
        procs = getattr(self, "_processes", None)
        if procs is None or len(procs) < self._max_workers:
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
            observed_blocked.append(signal.SIGINT in mask)
        return real_submit(self, fn, *args, **kwargs)

    monkeypatch.setattr(concurrent.futures.ProcessPoolExecutor, "submit", spy_submit)

    was_blocked = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set())
    results = search_files(tmp_path, "email", workers=2)
    assert len(results) == 40
    assert observed_blocked
    assert all(observed_blocked)
    now_blocked = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set())
    assert now_blocked == was_blocked


def test_validation_errors():
    with pytest.raises(ValueError, match="context_lines"):
        search_file("dummy.txt", "email", context_lines=-1)
    with pytest.raises(ValueError, match="context_lines"):
        list(iter_search_files("dummy.txt", "email", context_lines=-1))
    with pytest.raises(ValueError, match="workers"):
        list(iter_search_files("dummy.txt", "email", workers=0))
