import copy

import pytest

from console import message
from console.message import parse, render, stamp


def test_render_then_parse_round_trips():
    assert parse(render("hello\nworld", ["IMG's/a.JPG"])) == ("hello\nworld", ["IMG's/a.JPG"])
    assert parse(render("hello", [])) == ("hello", [])
    two = ["IMG's/a.JPG", "IMG's/clip.mp4"]
    assert parse(render("hello", two)) == ("hello", two)


def test_render_matches_the_documented_format():
    out = render("body", ["IMG's/a.JPG"]).decode()
    assert out.startswith("## Message\nbody\n")
    assert "## Image\nIMG's/a.JPG" in out
    assert out.endswith("\n")


def test_parse_handles_a_blank_image_section():
    raw = b"## Message\nbody\n\n## Image\n\n"
    assert parse(raw) == ("body", [])


def test_parse_handles_a_missing_image_section():
    assert parse(b"## Message\nbody\n") == ("body", [])


def test_parse_rejects_a_missing_message_section():
    with pytest.raises(ValueError):
        parse(b"## Image\nIMG's/a.JPG\n")


def test_parse_rejects_an_empty_message_section():
    with pytest.raises(ValueError):
        parse(b"## Message\n\n## Image\n\n")


def test_stamp_writes_every_slot(signal_config):
    original = copy.deepcopy(signal_config)
    out = stamp(signal_config, "new body", ["IMG's/b.JPG"])

    assert [s["message"] for s in out["schedule"]] == ["new body", "new body"]
    assert [s["image_path"] for s in out["schedule"]] == ["IMG's/b.JPG", "IMG's/b.JPG"]
    assert all("image_paths" not in s for s in out["schedule"])   # one file: config unchanged in shape
    # input is not mutated
    assert signal_config == original
    # nothing else changed
    assert out["groups"] == original["groups"]
    assert out["account"] == original["account"]


def test_stamp_clears_image_when_none(telegram_config):
    out = stamp(telegram_config, "body", [])
    assert out["schedule"][0]["image_path"] is None


def test_stamp_writes_every_file_and_the_first_for_older_automations(signal_config):
    files = ["IMG's/a.JPG", "IMG's/clip.mp4", "IMG's/c.png"]
    out = stamp(signal_config, "body", files)
    assert [(s["image_path"], s["image_paths"]) for s in out["schedule"]] == [(files[0], files)] * 2
    assert "image_paths" not in stamp(out, "body", files[:1])["schedule"][0]


def test_stray_headings_finds_a_line_the_parser_would_cut_at():
    raw = b"## Message\nline one\n## Notes\nline three\n\n## Image\n"
    assert message.stray_headings(raw) == [3]


def test_stray_headings_ignores_the_two_real_section_headings():
    assert message.stray_headings(b"## Message\nbody\n\n## Image\nIMG's/a.jpg\n") == []


def test_stray_headings_tolerates_trailing_whitespace_like_the_parse_regex():
    # _MSG_RE is "^## Message\s*\n", so "## Message   " is a real heading and
    # must not be reported as stray.
    assert message.stray_headings(b"## Message   \nbody\n\n## Image \n") == []


def test_stray_headings_catches_deeper_headings_too():
    # _MSG_RE stops at "^##", so "###" ends the section just as "##" does.
    assert message.stray_headings(b"## Message\nbody\n### Sub\nmore\n\n## Image\n") == [3]


def test_stray_headings_reports_position_only_never_content():
    raw = b"## Message\nbody\n## Secret Heading Text\nmore\n"
    assert message.stray_headings(raw) == [3]
