from signal_client import SignalClient


def test_a_voice_recording_is_sent_as_playable_audio(tmp_path):
    f = tmp_path / "voice-1.m4a"
    f.write_bytes(b"aac")
    assert SignalClient._encode_image(str(f)).startswith("data:audio/mp4;filename=voice-1.m4a;base64,")
