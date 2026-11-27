"""
list_groups.py — Discover all Signal groups available to the linked account.

Usage
-----
    python list_groups.py [--api-url URL] [--config PATH]

Flags
-----
--api-url URL    Override the base URL (default: http://127.0.0.1:8080).
--config  PATH   Path to config.json (default: config.json).

Loads SIGNAL_PHONE_NUMBER from the environment (or via .env through
python-dotenv if present), then prints a formatted table of every group
the API knows about.
"""

from __future__ import annotations

import argparse
import os
import sys

import requests
from dotenv import load_dotenv

# ── Try to pull secrets from .env automatically ───────────────────────────────
load_dotenv()


def _get_groups(api_url: str, phone_number: str, timeout: int = 10) -> list[dict]:
    """
    Call GET /v1/groups/{phone} and return the list of group objects.

    Raises
    ------
    SystemExit
        On any network or API error — prints a human-friendly message first.
    """
    url = f"{api_url.rstrip('/')}/v1/groups/{phone_number}"
    try:
        resp = requests.get(url, timeout=timeout)
    except requests.exceptions.ConnectionError:
        print(
            f"\n❌  Cannot reach the Signal API at {api_url}.\n"
            "    Is the container running?  →  docker compose up -d\n",
            file=sys.stderr,
        )
        sys.exit(1)
    except requests.exceptions.Timeout:
        print(
            f"\n❌  Request timed out after {timeout}s. The container may still be starting.\n",
            file=sys.stderr,
        )
        sys.exit(1)

    if resp.status_code == 400:
        print(
            "\n❌  Bad request — the phone number may not be registered.\n"
            f"    Response: {resp.text}\n"
            "    Did you complete the device-linking step?\n"
            "    See README § 4 for the QR-code flow.\n",
            file=sys.stderr,
        )
        sys.exit(1)

    if not resp.ok:
        print(
            f"\n❌  API returned HTTP {resp.status_code}: {resp.text}\n",
            file=sys.stderr,
        )
        sys.exit(1)

    data = resp.json()
    # The endpoint returns either a list or a dict with an error key
    if isinstance(data, dict) and "error" in data:
        print(f"\n❌  API error: {data['error']}\n", file=sys.stderr)
        sys.exit(1)

    return data if isinstance(data, list) else []


def _print_table(groups: list[dict]) -> None:
    """Render a clean, aligned table of group names and IDs."""
    if not groups:
        print("\n⚠️   No groups found for this account.\n")
        _print_sync_reminder()
        return

    # Extract display values — the API uses different key names across versions
    rows: list[tuple[str, str]] = []
    for g in groups:
        name = g.get("name") or g.get("title") or "(no name)"
        gid  = g.get("id")   or g.get("groupId") or "(unknown id)"
        rows.append((name, gid))

    # Compute column widths
    name_w = max(len("Group Name"), max(len(r[0]) for r in rows))
    id_w   = max(len("Group ID"),   max(len(r[1]) for r in rows))

    sep   = f"+-{'-' * name_w}-+-{'-' * id_w}-+"
    hdr   = f"| {'Group Name':<{name_w}} | {'Group ID':<{id_w}} |"
    hdr_sep = f"+-{'=' * name_w}-+-{'=' * id_w}-+"

    print(f"\n  Found {len(rows)} group(s):\n")
    print(sep)
    print(hdr)
    print(hdr_sep)
    for name, gid in rows:
        print(f"| {name:<{name_w}} | {gid:<{id_w}} |")
    print(sep)

    _print_sync_reminder()


def _print_sync_reminder() -> None:
    print(
        "\n💡  Missing a group?\n"
        "    Signal only syncs groups that have had recent activity on this\n"
        "    linked device. If a group is absent from the list above:\n"
        "      1. Open Signal on your phone.\n"
        "      2. Send any message in that group (even a space + delete).\n"
        "      3. Wait 10–15 seconds, then re-run this script.\n"
        "\n"
        "    Once you have the correct Group ID, copy it into your .env:\n"
        "      SIGNAL_GROUP_ID_1=<Group ID from the table above>\n"
        "    Then reference it in config.json as: \"${SIGNAL_GROUP_ID_1}\"\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="List all Signal groups available to the linked account."
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="Signal REST API base URL (default: value from config.json, or http://127.0.0.1:8080).",
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to config.json (default: config.json).",
    )
    args = parser.parse_args()

    # ── Resolve API URL ───────────────────────────────────────────────────────
    api_url = args.api_url
    if not api_url:
        try:
            from config_loader import load_config
            cfg = load_config(args.config)
            api_url = cfg.get("api", {}).get("base_url", "http://127.0.0.1:8080")
        except Exception:
            api_url = "http://127.0.0.1:8080"

    # ── Resolve phone number ──────────────────────────────────────────────────
    phone = os.environ.get("SIGNAL_PHONE_NUMBER", "").strip()
    if not phone:
        # Attempt to pull it from config as a fallback
        try:
            from config_loader import load_config
            cfg = load_config(args.config)
            phone = cfg.get("account", {}).get("phone_number", "").strip()
        except Exception:
            pass

    if not phone:
        print(
            "\n❌  SIGNAL_PHONE_NUMBER is not set.\n"
            "    Either export it in your shell:\n"
            "      export SIGNAL_PHONE_NUMBER=+15550001234\n"
            "    Or add it to your .env file (see .env.example).\n",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"\n🔍  Querying groups for {phone}  →  {api_url}")

    groups = _get_groups(api_url, phone)
    _print_table(groups)


if __name__ == "__main__":
    main()
