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

## Status

Work in progress. One-command setup (Docker Compose, a VPS bootstrap script
and a `doctor` check) is still being built; see `console/docs/` when it lands.

## Before you use it

- Telegram userbots break Telegram's rules on automation, and accounts can be
  limited. Use your own `api_id`/`api_hash`, and send at a human pace.
- signal-cli is GPLv3 and runs as its own program.
- Your VPS provider controls the hardware and could in principle read the disk.
