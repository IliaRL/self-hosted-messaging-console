# messaging console (self-hosted)

Schedule and send messages from your own Telegram and Signal accounts, and
read and answer your chats, from one private page on your own server.

- `console/`: the web console (FastAPI + a static page).
- `signal/`: the Signal automation (signal-cli, linked to your phone).
- `telegram/`: the Telegram automation (your own account via Telethon).

## Security model

Nothing is reachable from the internet. The console listens on `127.0.0.1`
and is reached only over your Tailscale tailnet, over HTTPS. Every API call
needs a passkey (Face ID or your device's unlock), and a passkey can only be
added with a one-time code made on the server itself. Your account sessions
and keys never leave the server.

## Setup

On a server with Docker and Tailscale (a bootstrap script for a fresh VPS is
coming), from this folder:

    cp .env.example .env && chmod 600 .env        # then fill it in
    cp signal/config.example.json signal/config.json
    cp telegram/config.example.json telegram/config.json
    mkdir -p secrets/telegram data/console && chmod 700 secrets secrets/telegram data/console
    docker compose build

Link your accounts. Do this on the server itself: these steps hand over
account access, so none of them is possible from the web page.

    docker compose run --rm telegram python first_login.py
    docker compose up -d signal-cli
    docker compose run --rm signal python link.py

Start everything, publish the console on your tailnet, and add your passkey:

    docker compose up -d
    sudo tailscale serve --bg 443 http://127.0.0.1:8765
    docker compose exec console python -m console.auth enroll

Open `https://<CONSOLE_RP_ID>` on your phone, tap "Add a passkey" and enter
the code. Lost the phone? `docker compose exec console python -m console.auth reset`,
then `docker compose restart console`.

The containers run as uid 1000 by default; set `APP_UID`/`APP_GID` in `.env`
to your own user's ids (`id -u`, `id -g`) so the folders stay yours.

## Before you use it

- Telegram userbots break Telegram's rules on automation, and accounts can be
  limited. Use your own `api_id`/`api_hash`, and send at a human pace.
- signal-cli is GPLv3 and runs as its own program.
- Your VPS provider controls the hardware and could in principle read the disk.
