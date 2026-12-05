"""Burn-in 2026-12-04: a wav attached in chat sent a vision-only model's turn
to the backup model. The compiler inlined audio whenever the model took images
OR audio; each kind now needs its own capability."""

from core.context.compiler import _expand_user_message_with_attachments


def _files(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 500)
    (tmp_path / "voice.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 100)
    return "see [attached: pic.png] and [attached: voice.wav]"


def _kinds(blocks):
    return [b["image_url"]["url"].split(";")[0] for b in blocks if b.get("type") == "image_url"]


def test_vision_only_model_gets_the_image_not_the_wav(tmp_path, monkeypatch):
    blocks, _ = _expand_user_message_with_attachments(
        _files(tmp_path, monkeypatch), 10_000_000, images=True, audio=False
    )
    assert _kinds(blocks) == ["data:image/png"]
    assert "[attached: voice.wav]" in blocks[0]["text"]  # stays a text marker


def test_audio_only_model_gets_the_wav_not_the_image(tmp_path, monkeypatch):
    blocks, _ = _expand_user_message_with_attachments(
        _files(tmp_path, monkeypatch), 10_000_000, images=False, audio=True
    )
    assert _kinds(blocks) == ["data:audio/wav"]


def test_default_still_inlines_both(tmp_path, monkeypatch):
    blocks, _ = _expand_user_message_with_attachments(_files(tmp_path, monkeypatch), 10_000_000)
    assert sorted(_kinds(blocks)) == ["data:audio/wav", "data:image/png"]
