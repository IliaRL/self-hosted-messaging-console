# Signal automation

Sends the console's scheduled messages to Signal groups and keeps your direct
messages for the console's Chats. It talks to signal-cli (the `signal-cli`
container), which is linked to your phone as a secondary device.

Setup and running: see the root README. Useful commands, run from the repo root:

    docker compose run --rm signal python link.py        # link to your Signal account
    docker compose run --rm signal python list_groups.py # groups this account is in

`config.json` (from `config.example.json`) holds groups and send times; the
console edits it. `${SIGNAL_PHONE_NUMBER}` is filled in from `.env`.
