"""MESSAGE.md is the source of truth for the body + photos/videos.

The regexes below are deliberately identical to update_message.py's, so the
console and that script always agree about the same file. stamp() reproduces
update_message.apply_to_config: it writes message + image_path into EVERY
schedule slot.

"## Image" holds one path per line (photos and videos, sent together, at most
MAX_MEDIA). A slot gets image_path = the first, so an automation that predates
"multi_media" still sends that one, plus image_paths = all of them when there
is more than one.

Message content passes through this module. It must never be logged, echoed in
an exception, or written anywhere other than MESSAGE.md and config.json.
"""

from __future__ import annotations

import copy
import re

_MSG_RE = re.compile(r"^## Message\s*\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)
_IMG_RE = re.compile(r"^## Image\s*\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)

# Named variants, identical to update_message.py's: "## Message: <name>" and
# "## Image: <name>" after the default sections. The default regexes above
# can't match these headings ("## Message" must end the line).
_VARIANT_MSG_RE = re.compile(r"^## Message: *(.+?) *\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)
_VARIANT_IMG_RE = re.compile(r"^## Image: *(.+?) *\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)
_VARIANT_HEADING_RE = re.compile(r"^## (Message|Image): *\S")


def parse(raw: bytes) -> tuple[str, list[str]]:
    text = raw.decode("utf-8")

    msg_match = _MSG_RE.search(text)
    if not msg_match:
        raise ValueError("MESSAGE.md has no '## Message' section")
    message = msg_match.group(1).strip()
    if not message:
        raise ValueError("MESSAGE.md '## Message' section is empty")

    img_match = _IMG_RE.search(text)
    return message, _paths(img_match.group(1)) if img_match else []


MAX_MEDIA = 10  # a Telegram album's limit; Signal takes the same


def _paths(section: str) -> list[str]:
    return [line.strip() for line in section.splitlines() if line.strip()]


def parse_variants(raw: bytes) -> list[dict]:
    """[{name, text, image_paths}] in file order; empty-bodied variants dropped."""
    text = raw.decode("utf-8")
    images = {m.group(1): _paths(m.group(2)) for m in _VARIANT_IMG_RE.finditer(text)}
    return [
        {"name": m.group(1), "text": m.group(2).strip(), "image_paths": images.get(m.group(1), [])}
        for m in _VARIANT_MSG_RE.finditer(text)
        if m.group(2).strip()
    ]


_KNOWN_HEADINGS = ("## Message", "## Image")


def stray_headings(raw: bytes) -> list[int]:
    """Line numbers of '##' lines that parse() will treat as a section break.

    A '##' line inside the body truncates parse() there, so the UI would show a
    short body and applying would overwrite the rest of the file with it. This
    is the one silent, unrecoverable failure, so the console detects it instead
    of asking the operator to eyeball a character count.

    Returns line numbers only — never the text of the line.
    """
    return [
        n
        for n, line in enumerate(raw.decode("utf-8").splitlines(), 1)
        if line.startswith("##") and line.strip() not in _KNOWN_HEADINGS
        and not _VARIANT_HEADING_RE.match(line)
    ]


def render(text: str, image_paths: list[str], variants: list[dict] = ()) -> bytes:
    out = f"## Message\n{text.strip()}\n\n## Image\n{chr(10).join(image_paths)}\n"
    for v in variants:
        out += (f"\n## Message: {v['name']}\n{v['text'].strip()}\n"
                f"\n## Image: {v['name']}\n{chr(10).join(v.get('image_paths') or [])}\n")
    return out.encode("utf-8")


def stamp(config: dict, text: str, image_paths: list[str], variants: list[dict] = ()) -> dict:
    """Write each slot's message + media: its named variant if it has one,
    otherwise the default — exactly what update_message.py does."""
    by_name = {v["name"]: v for v in variants}
    out = copy.deepcopy(config)
    for slot in out.get("schedule", []):
        v = by_name.get(slot.get("variant"))
        slot["message"] = v["text"].strip() if v else text
        files = list(v.get("image_paths") or []) if v else list(image_paths)
        slot["image_path"] = files[0] if files else None
        if len(files) > 1:
            slot["image_paths"] = files
        else:
            slot.pop("image_paths", None)  # one or none round-trips byte-identical
    return out
