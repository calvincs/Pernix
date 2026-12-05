"""A second identical await_workers() after a partial return is the expected
follow-up, not a tool cycle; the same answer twice still is one."""

from core.agent import StuckDetector


class _Reg:
    def exists(self, name):
        return True

    def get(self, name):
        return None


def _await():
    return [{"name": "await_workers", "arguments": "{}"}]


def test_second_await_after_a_partial_return_is_not_a_cycle():
    d = StuckDetector()
    d.evaluate("", _await(), {}, _Reg())
    d.mark_success("await_workers", {}, "[Partial: 1/2 done]\nWorkers: 1/2 done")
    d.evaluate("", _await(), {}, _Reg())
    assert "tool_cycle" not in d.behavioral_flags


def test_the_same_await_answer_twice_is_still_a_cycle():
    d = StuckDetector()
    d.evaluate("", _await(), {}, _Reg())
    d.mark_success("await_workers", {}, "Workers: 0/0 done")
    d.evaluate("", _await(), {}, _Reg())
    d.mark_success("await_workers", {}, "Workers: 0/0 done")
    d.evaluate("", _await(), {}, _Reg())
    assert "tool_cycle" in d.behavioral_flags
