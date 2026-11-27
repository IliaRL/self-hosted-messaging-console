# Telegram automation

Sends the console's scheduled messages from your own Telegram account (a
userbot, via Telethon) and keeps your direct messages for the console's Chats.

Setup and running: see the root README. Useful commands, run from the repo root:

    docker compose run --rm telegram python first_login.py   # log in once
    docker compose run --rm telegram python list_chats.py    # chats this account is in

Stop Telegram in the console (Service > Stop) before running any of these
after setup: the session file can't be open in two processes at once.

The session lives in `secrets/telegram/`, never in this folder, so the
console can't read it. `config.json` (from `config.example.json`) holds
recipients and send times; the console edits it.
