"""A refused paid worker must be told the concrete next step first: in a live
check the model retried the identical paid spawn after a refusal whose
"leave model empty" advice came last."""

from core.llm import routing_policy


def test_refusal_text_starts_with_the_local_retry():
    ok, text = routing_policy._refuse("vendor/big-model", "the user did not ask for it", None)
    assert ok is False
    assert text.startswith("Next step: call spawn_worker again with the same task and NO model argument")
    assert "Do not retry vendor/big-model" in text
    assert "not accepted: the user did not ask for it" in text
