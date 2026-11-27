import copy

from console.adapters import denormalize, normalize


def test_normalize_telegram(telegram_config):
    model = normalize("telegram", telegram_config)

    assert model["slots"][0] == {
        "time": "12:00",
        "mode": "interval",
        "days": None,
        "interval_days": 3,
        "enabled": True,
        "targets": None,
        "variant": None,
        "start": None,
        "date": None,
    }
    assert [r["type"] for r in model["recipients"]] == ["dm", "secret", "group"]
    assert model["recipients"][1] == {
        "type": "secret", "id": 222, "name": "Two", "enabled": False, "tags": [], "paused_until": None, "bypass_threshold": False
    }
    # user_id is not part of the UI model
    assert "user_id" not in model["recipients"][0]


def test_telegram_round_trip_is_lossless(telegram_config):
    original = copy.deepcopy(telegram_config)
    out = denormalize("telegram", normalize("telegram", telegram_config), telegram_config)
    assert out == original


def test_telegram_keeps_user_id_and_credentials(telegram_config):
    model = normalize("telegram", telegram_config)
    model["recipients"][0]["name"] = "Renamed"
    out = denormalize("telegram", model, telegram_config)

    assert out["recipients"][0]["name"] == "Renamed"
    assert out["recipients"][0]["user_id"] == 111
    assert out["account"]["api_hash"] == "${TELEGRAM_API_HASH}"
    assert out["secret"] == telegram_config["secret"]


def test_telegram_switching_interval_to_weekly_drops_interval_days(telegram_config):
    model = normalize("telegram", telegram_config)
    model["slots"][0]["mode"] = "weekly"
    model["slots"][0]["days"] = ["monday", "thursday"]
    out = denormalize("telegram", model, telegram_config)

    assert out["schedule"][0]["days"] == ["monday", "thursday"]
    assert "interval_days" not in out["schedule"][0]


def test_telegram_switching_weekly_to_interval_drops_days(telegram_config):
    cfg = copy.deepcopy(telegram_config)
    cfg["schedule"][0] = {
        "time": "08:00", "days": ["monday"], "message": "P", "image_path": None, "enabled": True
    }
    model = normalize("telegram", cfg)
    assert model["slots"][0]["mode"] == "weekly"

    model["slots"][0]["mode"] = "interval"
    model["slots"][0]["interval_days"] = 2
    out = denormalize("telegram", model, cfg)

    assert out["schedule"][0]["interval_days"] == 2
    assert "days" not in out["schedule"][0]


def test_telegram_add_and_remove_recipients(telegram_config):
    model = normalize("telegram", telegram_config)
    del model["recipients"][1]
    model["recipients"].append(
        {"type": "dm", "id": 999, "name": "New", "enabled": True}
    )
    out = denormalize("telegram", model, telegram_config)

    assert [r["id"] for r in out["recipients"]] == [111, -100444, 999]
    assert out["recipients"][2] == {"type": "dm", "id": 999, "name": "New", "enabled": True}


def test_telegram_tags_clear_removes_key(telegram_config):
    telegram_config["recipients"][0]["tags"] = ["family"]
    model = normalize("telegram", telegram_config)
    assert model["recipients"][0]["tags"] == ["family"]
    model["recipients"][0]["tags"] = []
    out = denormalize("telegram", model, telegram_config)
    assert "tags" not in out["recipients"][0]
    assert out["recipients"][0]["user_id"] == 111


def test_telegram_interval_start_is_written_and_dropped_with_the_mode(telegram_config):
    model = normalize("telegram", telegram_config)
    model["slots"][0]["start"] = "2026-11-21"
    out = denormalize("telegram", model, telegram_config)
    assert out["schedule"][0]["start"] == "2026-11-21"
    assert normalize("telegram", out)["slots"][0]["start"] == "2026-11-21"
    model = normalize("telegram", out)
    model["slots"][0].update(mode="weekly", days=["monday"])
    assert "start" not in denormalize("telegram", model, out)["schedule"][0]
