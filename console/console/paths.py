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


# Service control without the Docker socket: each automation container runs
# docker/supervise.sh, which obeys request files in control/supervisor/.
# {repo} arrives shell-quoted (services._cmd). Each verb waits until the
# supervisor confirms, so the answer the console shows is the real state.
_SUP = "{repo}/control/supervisor"
_UP = (f'test "$(cat {_SUP}/state 2>/dev/null)" = running'
       f' && test -n "$(find {_SUP}/alive -mmin -1 2>/dev/null)"')
_GONE = "echo \"the automation's container isn't answering\" >&2; exit 1"


def _service(platform: str) -> dict[str, str]:
    wait = "i=0; while [ $i -lt 30 ]; do {cond} && exit 0; i=$((i+1)); sleep 1; done; " + _GONE
    return {
        "status": _UP,
        "up": f"mkdir -p {_SUP} && rm -f {_SUP}/paused; " + wait.replace("{cond}", f"({_UP})"),
        "restart": (f"mkdir -p {_SUP} && rm -f {_SUP}/paused; old=$(cat {_SUP}/started 2>/dev/null); "
                    f"touch {_SUP}/restart; "
                    + wait.replace("{cond}", f'[ "$(cat {_SUP}/started 2>/dev/null)" != "$old" ] && ({_UP})')),
        "down": f"mkdir -p {_SUP} && touch {_SUP}/paused; " + wait.replace("{cond}", f"! ({_UP})"),
        "logs": "tail -n {n} {repo}/" + LOG_FILE[platform],
    }


SERVICE_CMDS: dict[tuple[str, str], dict[str, str]] = {
    (p, "local"): _service(p) for p in PLATFORMS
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
            "up": "touch {repo}/.running",
            "restart": "touch {repo}/.running",
            "down": "rm -f {repo}/.running",
            "status": "test -e {repo}/.running",
            "logs": "tail -n {n} {repo}/" + LOG_FILE[_key[0]],
        }
