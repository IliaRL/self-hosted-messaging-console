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

## Setup on a fresh VPS

Any Ubuntu LTS server with 2 GB of memory or more (signal-cli runs on Java).
Put your SSH public key in `/root/.ssh/authorized_keys` (most providers do
this when you create the server), log in as root, then:

    git clone <this repo> /opt/messaging-console
    cd /opt/messaging-console && ./bootstrap.sh

It turns on automatic security updates, creates a `console` user (it asks you
for a password, which only sudo uses), turns off SSH passwords and root login,
installs Docker and Tailscale, and asks you to sign the server in to your
tailnet. Before it closes the firewall to everything but Tailscale, it asks you
to check that `ssh console@<tailscale ip>` works from another device: from then
on that is the only way in, with your provider's web console as the rescue
path. Last, it publishes the console on your tailnet with Tailscale Serve
(turn on HTTPS for your tailnet if it asks), writes `CONSOLE_RP_ID` and your
user's ids into `.env`, and prints the next steps.

The `console` user is in the `docker` group, which is as good as root on that
server. Keep its SSH key safe.

Then log in as `console`, `cd /opt/messaging-console`, fill in the rest of
`.env`, run `docker compose build`, and go on to "Link your accounts".

## Setup on a server you already run

With Docker and Tailscale installed, from this folder:

    cp .env.example .env && chmod 600 .env        # then fill it in
    cp signal/config.example.json signal/config.json
    cp telegram/config.example.json telegram/config.json
    mkdir -p secrets/telegram data/console && chmod 700 secrets secrets/telegram data/console
    sudo tailscale serve --bg --https=443 http://127.0.0.1:8765
    docker compose build

Keep inbound ports closed except over Tailscale; nothing here needs one.

## Link your accounts

Do this on the server itself: these steps hand over account access, so none of
them is possible from the web page.

    docker compose run --rm telegram python first_login.py
    docker compose up -d signal-cli
    docker compose run --rm signal python link.py

Start everything and add your passkey:

    docker compose up -d
    docker compose exec console python -m console.auth enroll

Open `https://<CONSOLE_RP_ID>` on your phone, tap "Add a passkey" and enter
the code. Lost the phone? `docker compose exec console python -m console.auth reset`,
then `docker compose restart console`.

The containers run as uid 1000 by default; set `APP_UID`/`APP_GID` in `.env`
to your own user's ids (`id -u`, `id -g`) so the folders stay yours.

## Check it's locked

    sudo ./doctor.sh

It checks, rather than assumes: the firewall drops everything but Tailscale;
nothing listens on a public address that the firewall doesn't close, and no
container port is published past `127.0.0.1` (Docker would skip the firewall);
SSH takes keys only and no root; security updates are automatic; `.env` and
the secrets are yours alone; the passkey lock is on and the console can't see
your secrets; every image is pinned and every container runs without root,
capabilities or the Docker socket. FAIL means a way in (exit code 1); WARN
means something isn't finished, such as an account not linked yet. Run it
after setup and after any change to the server.

## Before you use it

- Telegram userbots break Telegram's rules on automation, and accounts can be
  limited. Use your own `api_id`/`api_hash`, and send at a human pace.
- signal-cli is GPLv3 and runs in its own container; this repo doesn't include it.
- Your VPS provider controls the hardware and could in principle read the disk.

## Contributing

Turn on the secret check before your first commit (needs `gitleaks`):

    git config core.hooksPath .githooks

CI runs the same check over the whole history, plus the tests. Never commit a
real `.env`, session, config, message or log; `.gitignore` covers them, and
tests use made-up data only.

## License

MIT, see `LICENSE`. signal-cli and the other dependencies keep their own licenses.
