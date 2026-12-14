from click.testing import CliRunner

from pattern_seek.cli import main
from pattern_seek.output import format_matches
from pattern_seek.patterns import COMPILED_PATTERNS, find_pattern_matches


def test_csv_in_subdirectory(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "rows.csv").write_text(
        "a@example.org,first_last,b@example.net\n", encoding="utf8"
    )
    result = CliRunner().invoke(main, ["--no-color", str(tmp_path)])
    assert result.exit_code == 0
    assert "a@example.org" in result.output and "b@example.net" in result.output
    assert "\x1b" not in result.output


def test_missing_path(tmp_path):
    result = CliRunner().invoke(main, [str(tmp_path / "missing")])
    assert result.exit_code == 1
    assert "Path not found" in result.output and "No matches" not in result.output


def test_text_options(tmp_path):
    path = tmp_path / "notes[1].txt"
    path.write_text("test TEST\n", encoding="utf8")
    run = CliRunner().invoke
    assert run(main, ["-h"]).exit_code == 0
    assert run(main, ["-C", "-1", str(path)]).exit_code == 2
    assert run(main, ["-p", "text", str(path)]).exit_code == 1
    result = run(
        main, ["--no-color", "-p", "all", "-p", "text", "-t", "TEST", "-c", str(path)]
    )
    assert result.exit_code == 0 and "Line 1: TEST" in result.output
    assert "text" not in COMPILED_PATTERNS


def test_plain_output_and_repeated_matches():
    matches = find_pattern_matches("cat cat", "text", text_pattern="cat")
    matches[1]["context_line"] = "cat cat"
    assert "Line 1: cat \x1b" in format_matches(matches[1:])
    entries = [
        {"file": "one", "matches": matches},
        {"file": "two", "error": "bad"},
        {"file": "three", "matches": []},
    ]
    assert "\x1b" not in format_matches(entries, colored=False, include_file_info=True)


def test_complete_addresses():
    text = "2001:db8::1 ::ffff:192.0.2.1 :::1 192.168.1.1.1"
    assert [m["match"] for m in find_pattern_matches(text, "ip")] == [
        "2001:db8::1",
        "::ffff:192.0.2.1",
    ]
