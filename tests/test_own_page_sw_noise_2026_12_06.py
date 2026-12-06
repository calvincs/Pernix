"""The browser tool's own service-worker block is not a page error (2026-12-06).

service_workers="block" runs a script that reads navigator.serviceWorker; on
a sandboxed own workspace page that read throws, and the agent was shown the
error as if its page had a bug.
"""

from core.extensions.web import is_own_harness_pageerror


def test_the_sandboxed_service_worker_read_is_filtered():
    msg = (
        "Failed to read the 'serviceWorker' property from 'Navigator': Service worker is disabled "
        "because the context is sandboxed and lacks the 'allow-same-origin' flag."
    )
    assert is_own_harness_pageerror(msg)


def test_a_real_page_error_is_kept():
    assert not is_own_harness_pageerror("ReferenceError: foo is not defined")
    assert not is_own_harness_pageerror("")
