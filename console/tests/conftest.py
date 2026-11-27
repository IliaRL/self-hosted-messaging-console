import pytest

from console import auth, paths


@pytest.fixture(autouse=True)
def _unlocked(monkeypatch):
    monkeypatch.setattr(auth, "DISABLED", True)


@pytest.fixture(autouse=True)
def _pin_root(monkeypatch):
    """Pin the automations' folder so a deployment's CONSOLE_ROOT can't leak in.
    Tests that need real files monkeypatch HOME to a tmp_path themselves."""
    monkeypatch.setattr(paths, "HOME", {"local": "/srv/app"})


@pytest.fixture
def signal_config():
    return {
        "api": {"base_url": "http://127.0.0.1:8080", "timeout_seconds": 30},
        "min_messages_threshold": 8,
        "account": {"phone_number": "${SIGNAL_PHONE_NUMBER}"},
        "groups": [
            {"id": "group.AAAA", "name": "Alpha", "enabled": True},
            {"id": "group.BBBB", "name": "Beta", "enabled": False},
        ],
        "schedule": [
            {
                "time": "09:00",
                "days": ["monday", "wednesday"],
                "message": "PLACEHOLDER",
                "image_path": None,
                "enabled": True,
            },
            {
                "time": "18:30",
                "days": ["friday"],
                "message": "PLACEHOLDER",
                "image_path": "IMG's/x.JPG",
                "enabled": False,
            },
        ],
        "logging": {
            "level": "INFO",
            "log_file": "logs/signal_automation.log",
            "max_bytes": 1000000,
            "backup_count": 3,
        },
    }


@pytest.fixture
def telegram_config():
    return {
        "account": {
            "api_id": "${TELEGRAM_API_ID}",
            "api_hash": "${TELEGRAM_API_HASH}",
            "session": "logs/telegram.session",
        },
        "secret": {"db_path": "logs/secret_chats.db", "auto_accept": True, "ttl_seconds": 0},
        "min_messages_threshold": 8,
        "recipients": [
            {"type": "dm", "id": 111, "name": "One", "user_id": 111, "enabled": True},
            {"type": "secret", "id": 222, "name": "Two", "user_id": 333, "enabled": False},
            {"type": "group", "id": -100444, "name": "Three", "enabled": True},
        ],
        "schedule": [
            {
                "time": "12:00",
                "interval_days": 3,
                "message": "PLACEHOLDER",
                "image_path": None,
                "enabled": True,
            }
        ],
        "logging": {
            "level": "INFO",
            "log_file": "logs/telegram_automation.log",
            "max_bytes": 1000000,
            "backup_count": 3,
        },
    }
