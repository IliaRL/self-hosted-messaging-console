"""Repo layout and the service command table.

One server runs the console and both automations. The host id stays "local"
(the machine this console runs on) so the API's host field and every caller
keep working; there is no second host any more.
"""

from __future__ import annotations

import os

PLATFORMS = ("signal", "telegram")
HOSTS = ("local",)  # ponytail: one host; the id survives only as the API's host field

# The folder holding the automations: the repo root (this console's parent
# folder) unless CONSOLE_ROOT says otherwise, e.g. /data in a container.
ROOT = os.environ.get("CONSOLE_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

HOME = {"local": ROOT}

REPO_DIR = {"signal": "signal", "telegram": "telegram"}

IMG_SUBDIR = "IMG's"

LOG_FILE = {
    "signal": "logs/signal_automation.log",
    "telegram": "logs/telegram_automation.log",
}


def repo_path(platform: str, host: str) -> str:
    return f"{HOME[host]}/{REPO_DIR[platform]}"


def config_path(platform: str, host: str) -> str:
    return f"{repo_path(platform, host)}/config.json"


def message_path(platform: str, host: str) -> str:
    return f"{repo_path(platform, host)}/MESSAGE.md"


def img_dir(platform: str, host: str) -> str:
    return f"{repo_path(platform, host)}/{IMG_SUBDIR}"


# ponytail: pm2 until Phase 2 replaces these with control-file requests.
SERVICE_CMDS: dict[tuple[str, str], dict[str, str]] = {
    ("signal", "local"): {
        "up": "pm2 restart signal-automation signal-automation-monitor --update-env",
        "down": "pm2 stop signal-automation signal-automation-monitor",
        "restart": "pm2 restart signal-automation signal-automation-monitor --update-env",
        "status": "pm2 pid signal-automation | grep -q '[1-9]'",
        "logs": "pm2 logs signal-automation --lines {n} --nostream",
    },
    ("telegram", "local"): {
        "up": "pm2 restart telegram-automation --update-env",
        "down": "pm2 stop telegram-automation",
        "restart": "pm2 restart telegram-automation --update-env",
        "status": "pm2 pid telegram-automation | grep -q '[1-9]'",
        "logs": "pm2 logs telegram-automation --lines {n} --nostream",
    },
}


# Dev/demo mode. CONSOLE_FAKE_ROOT=<dir> points the host at <dir>/local and
# stubs every service command to a marker file, so the UI can be driven
# against synthetic repos (dev/seed.py) without reading or restarting
# anything real. Never set in a deployment.
FAKE_ROOT = os.environ.get("CONSOLE_FAKE_ROOT")
if FAKE_ROOT:
    HOME = {h: f"{FAKE_ROOT}/{h}" for h in HOSTS}
    for _key in SERVICE_CMDS:
        SERVICE_CMDS[_key] = {
            "up": "touch '{repo}/.running'",
            "restart": "touch '{repo}/.running'",
            "down": "rm -f '{repo}/.running'",
            "status": "test -e '{repo}/.running'",
            "logs": "tail -n {n} '{repo}/" + LOG_FILE[_key[0]] + "'",
        }
