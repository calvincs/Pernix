"""Image parts are counted from their size, and a per-model factor scales history.

A flat 85 tokens per picture under-counted a 2048 px picture by ~3,000
tokens. The estimate is now one token per patch (image_token_patch_px), read
from the data URL's header, erring high.
"""

import base64
import io

import pytest

from core.context import tokens as tok
from core.context.tokens import estimate_image_tokens, get_estimator, model_factor


def _data_url(size, fmt):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (120, 30, 200)).save(buf, format=fmt)
    mime = "png" if fmt == "PNG" else "jpeg"
    return f"data:image/{mime};base64," + base64.b64encode(buf.getvalue()).decode()


def _part(url):
    return {"type": "image_url", "image_url": {"url": url}}


@pytest.fixture(autouse=True)
def _fresh_cache():
    tok._image_token_cache.clear()
    yield
    tok._image_token_cache.clear()


def test_sizes_are_counted_by_patch():
    small = estimate_image_tokens(_part(_data_url((512, 512), "PNG")))
    large = estimate_image_tokens(_part(_data_url((2048, 1365), "JPEG")))
    assert 350 <= small <= 450
    assert 3_300 <= large <= 4_000


def test_message_count_uses_the_image_estimate():
    msg = {"role": "user", "content": [{"type": "text", "text": "look"}, _part(_data_url((512, 512), "PNG"))]}
    assert get_estimator().count_message(msg) > 350


def test_undecodable_image_assumes_the_largest_picture(monkeypatch):
    monkeypatch.setattr("config.settings.image_max_edge", 2048)
    broken = estimate_image_tokens(_part("data:image/png;base64,bm90IGFuIGltYWdl"))
    remote = estimate_image_tokens(_part("https://example.invalid/picture.png"))
    assert broken == remote > 5_000
    assert broken != 85


def test_patch_size_setting_is_read(monkeypatch):
    url = _data_url((512, 512), "PNG")
    monkeypatch.setattr("config.settings.image_token_patch_px", 14, raising=False)
    assert estimate_image_tokens(_part(url)) == 37 * 37 + 32


def test_second_count_does_not_decode_again(monkeypatch):
    url = _data_url((640, 480), "PNG")
    calls = []
    real = tok._image_size

    def counting(u):
        calls.append(u)
        return real(u)

    monkeypatch.setattr(tok, "_image_size", counting)
    first = estimate_image_tokens(_part(url))
    second = estimate_image_tokens(_part(url))
    assert first == second
    assert len(calls) == 1


def test_model_factor_default_and_clamp(monkeypatch):
    monkeypatch.setattr(
        "config.settings.token_estimate_factors",
        {"m-a": 1.2, "m-huge": 5.0, "m-tiny": 0.1, "m-bad": "x"},
        raising=False,
    )
    assert model_factor("m-a") == 1.2
    assert model_factor("other") == 1.0
    assert model_factor("m-huge") == 1.5
    assert model_factor("m-tiny") == 0.8
    assert model_factor("m-bad") == 1.0
    assert model_factor("") == 1.0


def test_factor_shrinks_history_budget_for_that_model_only(monkeypatch):
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session(title="factor")
    db.add_message(sid, "user", "hello")

    def budget(model):
        return compile_context(sid, context_budget=100_000, max_output_tokens=4_000, model_name=model).history_budget

    base_a, base_b = budget("m-a"), budget("m-b")
    monkeypatch.setattr("config.settings.token_estimate_factors", {"m-a": 1.2}, raising=False)
    assert budget("m-a") == int(base_a / 1.2)
    assert budget("m-b") == base_b


def test_fitting_off_caps_the_estimate_at_2048(monkeypatch):
    monkeypatch.setattr("config.settings.image_max_edge", 0)
    huge = estimate_image_tokens(_part(_data_url((3000, 1000), "PNG")))
    assert huge == 74 * 36 + 32  # width capped at 2048, height as read
    assert estimate_image_tokens(_part("https://example.invalid/x.png")) == 74 * 74 + 32
