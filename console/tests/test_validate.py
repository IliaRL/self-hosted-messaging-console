from console.validate import validate

ALWAYS = lambda p: True
NEVER = lambda p: False


def model(**over):
    base = {
        "slots": [
            {"time": "09:00", "mode": "weekly", "days": ["monday"], "interval_days": None, "enabled": True}
        ],
        "recipients": [{"type": "group", "id": "group.A", "name": "A", "enabled": True}],
        "threshold": 8,
        "message": {"text": "body", "image_paths": []},
    }
    base.update(over)
    return base


def test_valid_model_has_no_errors():
    assert validate("signal", model(), ALWAYS) == []


def test_bad_time_is_rejected_by_field_path():
    m = model(slots=[{"time": "25:00", "mode": "weekly", "days": ["monday"], "interval_days": None, "enabled": True}])
    assert validate("signal", m, ALWAYS) == ["slots[0].time"]


def test_bad_day_name_is_rejected():
    m = model(slots=[{"time": "09:00", "mode": "weekly", "days": ["funday"], "interval_days": None, "enabled": True}])
    assert validate("signal", m, ALWAYS) == ["slots[0].days"]


def test_empty_days_is_rejected():
    m = model(slots=[{"time": "09:00", "mode": "weekly", "days": [], "interval_days": None, "enabled": True}])
    assert validate("signal", m, ALWAYS) == ["slots[0].days"]


def test_interval_days_must_be_at_least_one():
    m = model(slots=[{"time": "09:00", "mode": "interval", "days": None, "interval_days": 0, "enabled": True}])
    assert validate("telegram", m, ALWAYS) == ["slots[0].interval_days"]


def test_signal_cannot_use_interval_mode():
    m = model(slots=[{"time": "09:00", "mode": "interval", "days": None, "interval_days": 3, "enabled": True}])
    assert validate("signal", m, ALWAYS) == ["slots[0].mode"]


def test_missing_image_is_rejected():
    m = model(message={"text": "body", "image_paths": ["IMG's/gone.JPG"]})
    assert validate("signal", m, NEVER) == ["message.image_paths"]


def test_several_files_need_the_multi_media_runner_and_a_sane_list():
    two = {"text": "body", "image_paths": ["IMG's/a.JPG", "IMG's/b.mp4"]}
    assert validate("signal", model(message=two), ALWAYS) == ["runner"]
    assert validate("signal", model(message=two), ALWAYS, {"multi_media"}) == []
    eleven = {"text": "body", "image_paths": [f"IMG's/{i}.JPG" for i in range(11)]}
    assert "message.image_paths" in validate("signal", model(message=eleven), ALWAYS, {"multi_media"})
    twice = {"text": "body", "image_paths": ["IMG's/a.JPG", "IMG's/a.JPG"]}
    assert "message.image_paths" in validate("signal", model(message=twice), ALWAYS, {"multi_media"})


def test_no_image_configured_is_fine():
    assert validate("signal", model(), NEVER) == []


def test_empty_recipient_id_is_rejected():
    m = model(recipients=[{"type": "group", "id": "", "name": "A", "enabled": True}])
    assert validate("signal", m, ALWAYS) == ["recipients[0].id"]


def test_bad_recipient_type_is_rejected():
    m = model(recipients=[{"type": "carrier-pigeon", "id": "x", "name": "A", "enabled": True}])
    assert validate("telegram", m, ALWAYS) == ["recipients[0].type"]


def test_negative_threshold_is_rejected():
    assert validate("signal", model(threshold=-1), ALWAYS) == ["threshold"]


def test_disabling_everything_is_allowed():
    m = model(
        slots=[{"time": "09:00", "mode": "weekly", "days": ["monday"], "interval_days": None, "enabled": False}],
        recipients=[{"type": "group", "id": "group.A", "name": "A", "enabled": False}],
    )
    assert validate("signal", m, ALWAYS) == []


def test_empty_message_text_is_rejected():
    assert validate("signal", model(message={"text": "  ", "image_paths": []}), ALWAYS) == ["message.text"]


def test_all_errors_are_reported_together():
    m = model(
        slots=[{"time": "nope", "mode": "weekly", "days": [], "interval_days": None, "enabled": True}],
        threshold=-3,
    )
    assert validate("signal", m, ALWAYS) == ["slots[0].time", "slots[0].days", "threshold"]


def test_errors_never_leak_values():
    m = model(message={"text": "SECRET BODY", "image_paths": []}, threshold=-1)
    for err in validate("signal", m, ALWAYS):
        assert "SECRET" not in err


def test_message_text_with_line_starting_hash_hash_is_rejected():
    body = "line one\n## looks like a markdown heading\nline three"
    assert validate("signal", model(message={"text": body, "image_paths": []}), ALWAYS) == ["message.text"]


def test_message_text_with_mid_line_hash_hash_is_accepted():
    body = "see the ## symbol here, not at line start"
    assert validate("signal", model(message={"text": body, "image_paths": []}), ALWAYS) == []


def test_interval_start_needs_a_date_and_the_runner_feature():
    slot = {"time": "09:00", "mode": "interval", "days": None, "interval_days": 2, "enabled": True}
    ok = model(slots=[{**slot, "start": "2026-11-21"}])
    assert validate("telegram", ok, ALWAYS, {"interval_start"}) == []
    assert validate("telegram", ok, ALWAYS) == ["runner"]   # an older automation counts from its restart
    assert validate("telegram", model(slots=[{**slot, "start": "soon"}]), ALWAYS, {"interval_start"}) == ["slots[0].start"]
