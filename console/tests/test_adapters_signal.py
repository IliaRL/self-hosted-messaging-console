import copy

from console.adapters import denormalize, normalize


def test_normalize_signal(signal_config):
    model = normalize("signal", signal_config)

    assert model["threshold"] == 8
    assert model["recipients"] == [
        {"type": "group", "id": "group.AAAA", "name": "Alpha", "enabled": True, "tags": [], "paused_until": None, "bypass_threshold": False},
        {"type": "group", "id": "group.BBBB", "name": "Beta", "enabled": False, "tags": [], "paused_until": None, "bypass_threshold": False},
    ]
    assert model["slots"][0] == {
        "time": "09:00",
        "mode": "weekly",
        "days": ["monday", "wednesday"],
        "interval_days": None,
        "enabled": True,
        "targets": None,
        "variant": None,
        "start": None,
        "date": None,
    }
    assert model["slots"][1]["time"] == "18:30"
    assert model["slots"][1]["enabled"] is False


def test_signal_round_trip_is_lossless(signal_config):
    original = copy.deepcopy(signal_config)
    out = denormalize("signal", normalize("signal", signal_config), signal_config)
    assert out == original


def test_signal_denormalize_applies_edits_and_keeps_untouched_keys(signal_config):
    model = normalize("signal", signal_config)
    model["threshold"] = 12
    model["slots"][0]["time"] = "07:15"
    model["slots"][0]["days"] = ["tuesday"]
    model["recipients"][1]["enabled"] = True

    out = denormalize("signal", model, signal_config)

    assert out["min_messages_threshold"] == 12
    assert out["schedule"][0]["time"] == "07:15"
    assert out["schedule"][0]["days"] == ["tuesday"]
    assert out["groups"][1]["enabled"] is True
    # untouched keys survive verbatim, including the env token
    assert out["account"]["phone_number"] == "${SIGNAL_PHONE_NUMBER}"
    assert out["api"] == signal_config["api"]
    assert out["logging"] == signal_config["logging"]
    # message + image are owned by message.stamp, not by the adapter
    assert out["schedule"][0]["message"] == "PLACEHOLDER"
    assert out["schedule"][0]["image_path"] is None


def test_signal_new_slot_gets_message_placeholders(signal_config):
    model = normalize("signal", signal_config)
    model["slots"].append(
        {"time": "21:00", "mode": "weekly", "days": ["sunday"], "interval_days": None, "enabled": True}
    )
    out = denormalize("signal", model, signal_config)
    assert len(out["schedule"]) == 3
    assert out["schedule"][2]["message"] == ""
    assert out["schedule"][2]["image_path"] is None
    assert "interval_days" not in out["schedule"][2]


def test_signal_slots_never_gain_interval_days(signal_config):
    model = normalize("signal", signal_config)
    model["slots"][0]["mode"] = "interval"
    model["slots"][0]["interval_days"] = 5
    out = denormalize("signal", model, signal_config)
    # the adapter refuses to emit a shape signal's scheduler cannot read
    assert "interval_days" not in out["schedule"][0]
    assert out["schedule"][0]["days"] == ["monday", "wednesday"]


def test_signal_removing_a_recipient_shrinks_groups(signal_config):
    model = normalize("signal", signal_config)
    del model["recipients"][0]
    out = denormalize("signal", model, signal_config)
    assert [g["id"] for g in out["groups"]] == ["group.BBBB"]


# --- Regression tests: round-trip losslessness defects found in review ---


def test_merge_extras_disambiguates_duplicate_recipient_ids():
    # Finding 1: two recipients sharing an id must not collapse onto the
    # same original entry's extras (user_id) — that sends a message to the
    # wrong person for a "secret" recipient.
    raw = {
        "min_messages_threshold": 8,
        "recipients": [
            {"type": "dm", "id": 111, "name": "A", "enabled": True, "user_id": 1},
            {"type": "dm", "id": 111, "name": "B", "enabled": False, "user_id": 2},
        ],
        "schedule": [],
    }
    model = normalize("telegram", raw)
    out = denormalize("telegram", model, raw)
    assert out["recipients"][0]["user_id"] == 1
    assert out["recipients"][1]["user_id"] == 2


def test_merge_extras_disambiguates_int_and_str_id_collision():
    # Same defect, triggered by int 111 and str "111" colliding under str().
    raw = {
        "min_messages_threshold": 8,
        "recipients": [
            {"type": "dm", "id": 111, "name": "A", "enabled": True, "user_id": 1},
            {"type": "dm", "id": "111", "name": "B", "enabled": False, "user_id": 2},
        ],
        "schedule": [],
    }
    model = normalize("telegram", raw)
    out = denormalize("telegram", model, raw)
    assert out["recipients"][0]["user_id"] == 1
    assert out["recipients"][1]["user_id"] == 2


def test_denormalize_preserves_absent_days_key_when_unedited():
    # Finding 2: telegram-automation/scheduler.py reads a missing "days" key
    # as "fire every day"; days:[] means "never". Write-back must not turn
    # the former into the latter for a slot the user never touched.
    raw = {
        "min_messages_threshold": 8,
        "recipients": [],
        "schedule": [
            {"time": "09:00", "message": "P", "image_path": None, "enabled": True}
        ],
    }
    model = normalize("telegram", raw)
    out = denormalize("telegram", model, raw)
    assert "days" not in out["schedule"][0]
    assert "interval_days" not in out["schedule"][0]


def test_denormalize_does_not_inject_threshold_when_absent():
    # Finding 3: read-modify-write must not add a key the file didn't have.
    raw = {"recipients": [], "schedule": []}
    model = normalize("telegram", raw)
    out = denormalize("telegram", model, raw)
    assert "min_messages_threshold" not in out


def test_denormalize_adds_threshold_key_when_user_edits_it_from_absent():
    # A real edit away from the default must still land — absence-preserving
    # must not turn into refusing to ever write the key.
    raw = {"recipients": [], "schedule": []}
    model = normalize("telegram", raw)
    model["threshold"] = 12
    out = denormalize("telegram", model, raw)
    assert out["min_messages_threshold"] == 12


def test_tags_round_trip_and_absent_tags_write_no_key(signal_config):
    model = normalize("signal", signal_config)
    model["recipients"][0]["tags"] = ["core"]
    out = denormalize("signal", model, signal_config)
    assert out["groups"][0]["tags"] == ["core"]
    assert "tags" not in out["groups"][1]
    assert normalize("signal", out)["recipients"][0]["tags"] == ["core"]


def test_untouched_config_round_trips_identically(signal_config):
    assert denormalize("signal", normalize("signal", signal_config), signal_config) == signal_config


def test_phase2_keys_round_trip_and_clear_without_residue(signal_config):
    model = normalize("signal", signal_config)
    model["slots"][0]["targets"] = {"tags": ["core"], "ids": []}
    model["slots"][0]["variant"] = "weekend"
    model["slots"][1].update(mode="once", date="2026-12-24", days=None)
    model["recipients"][0].update(paused_until="2026-11-01", bypass_threshold=True)
    model["pacing"] = {"min_seconds": 10, "max_seconds": 30}
    model["blackout_dates"] = ["2026-12-25", "2026-12-25"]
    out = denormalize("signal", model, signal_config)
    assert out["schedule"][0]["targets"] == {"tags": ["core"], "ids": []}
    assert out["schedule"][0]["variant"] == "weekend"
    assert out["schedule"][1]["date"] == "2026-12-24" and "days" not in out["schedule"][1]
    assert out["groups"][0]["paused_until"] == "2026-11-01" and out["groups"][0]["bypass_threshold"] is True
    assert out["pacing"] == {"min_seconds": 10, "max_seconds": 30}
    assert out["blackout_dates"] == ["2026-12-25"]
    again = normalize("signal", out)
    assert again["slots"][1]["mode"] == "once" and again["slots"][0]["variant"] == "weekend"

    # clearing everything returns the original config exactly
    back = normalize("signal", out)
    back["slots"][0].update(targets={"tags": [], "ids": []}, variant=None)
    back["slots"][1].update(mode="weekly", date=None, days=["friday"])
    back["recipients"][0].update(paused_until=None, bypass_threshold=False)
    back["pacing"], back["blackout_dates"] = None, []
    assert denormalize("signal", back, out) == signal_config
