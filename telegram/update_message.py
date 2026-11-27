"""
update_message.py — Apply the message and image from MESSAGE.md to all
schedule slots in config.json.

Usage
-----
    python update_message.py

Edit MESSAGE.md first, then run this script. The scheduler will pick up
the new message automatically on its next restart.

Ported from signal-automation — identical behaviour: overwrites the
``message`` and ``image_path`` fields in *every* schedule slot.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MESSAGE_FILE = Path(__file__).parent / "MESSAGE.md"
CONFIG_FILE  = Path(__file__).parent / "config.json"


def parse_message_file(path: Path) -> tuple[str, str | None]:
    """
    Read MESSAGE.md and return (message_text, image_path).

    Expected format
    ---------------
    ## Message
    <one or more lines of text>

    ## Image
    <absolute or relative path — or leave blank / omit section for no image>
    """
    text = path.read_text(encoding="utf-8")

    # ── Message section ──────────────────────────────────────────────────────
    msg_match = re.search(
        r"^## Message\s*\n(.*?)(?=^##|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if not msg_match:
        print("ERROR: Could not find a '## Message' section in MESSAGE.md.", file=sys.stderr)
        sys.exit(1)

    message = msg_match.group(1).strip()
    if not message:
        print("ERROR: The '## Message' section in MESSAGE.md is empty.", file=sys.stderr)
        sys.exit(1)

    # ── Image section (optional) ─────────────────────────────────────────────
    img_match = re.search(
        r"^## Image\s*\n(.*?)(?=^##|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    image_path: str | None = None
    if img_match:
        candidate = img_match.group(1).strip()
        if candidate:
            image_path = candidate

    return message, image_path


# Named variants: "## Message: <name>" / "## Image: <name>" sections after the
# default ones. A slot with "variant": "<name>" gets that text instead of the
# default. The default regexes above never match these headings ("## Message"
# must be followed by end of line), so files without variants parse as before.
_VARIANT_MSG_RE = re.compile(r"^## Message: *(.+?) *\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)
_VARIANT_IMG_RE = re.compile(r"^## Image: *(.+?) *\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL)


def parse_variants(path: Path) -> dict[str, tuple[str, str | None]]:
    """Return {name: (message, image_path)} for every named variant."""
    text = path.read_text(encoding="utf-8")
    images = {m.group(1): (m.group(2).strip() or None) for m in _VARIANT_IMG_RE.finditer(text)}
    return {
        m.group(1): (m.group(2).strip(), images.get(m.group(1)))
        for m in _VARIANT_MSG_RE.finditer(text)
        if m.group(2).strip()
    }


def apply_to_config(
    message: str,
    image_path: str | None,
    config_path: Path,
    variants: dict[str, tuple[str, str | None]] | None = None,
) -> int:
    """
    Overwrite the 'message' and 'image_path' fields in every schedule slot
    inside config.json — the default message, or the slot's named variant.
    Returns the number of slots updated.
    """
    variants = variants or {}
    cfg = json.loads(config_path.read_text(encoding="utf-8"))

    slots = cfg.get("schedule", [])
    updated = 0
    for slot in slots:
        slot["message"], images = variants.get(slot.get("variant"), (message, image_path))
        # "## Image" holds one path per line; the console writes several the same way.
        files = [line.strip() for line in (images or "").splitlines() if line.strip()]
        slot["image_path"] = files[0] if files else None
        if len(files) > 1:
            slot["image_paths"] = files
        else:
            slot.pop("image_paths", None)
        updated += 1

    config_path.write_text(
        json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return updated


def main() -> None:
    print(f"Reading  → {MESSAGE_FILE}")
    message, image_path = parse_message_file(MESSAGE_FILE)

    print(f"Updating → {CONFIG_FILE}")
    variants = parse_variants(MESSAGE_FILE)
    n = apply_to_config(message, image_path, CONFIG_FILE, variants)

    print(f"\n✅  Done — updated {n} schedule slot(s).")
    print(f"   Message : updated ({len(message)} characters; content not shown)")
    print(f"   Image   : {'configured' if image_path else '(none)'}")
    if variants:
        print(f"   Variants: {len(variants)} ({', '.join(sorted(variants))})")
    print("\nRestart Telegram (console > Service > Restart) to pick up the changes.")


if __name__ == "__main__":
    main()
