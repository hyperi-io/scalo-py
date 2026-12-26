#  Project:   scalo
#  File:      tests/unit/test_pytest_settings.py
#  Purpose:   Prove pytest's settings leave a test's stderr alone
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED
"""pytest's live log (``log_cli``) puts its own stderr back at each log record."""

import io
import logging
import sys
import threading


def test_a_log_record_from_another_thread_leaves_a_replaced_stderr_in_place(monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)

    thread = threading.Thread(target=logging.getLogger("elsewhere").warning, args=("collector unreachable",))
    thread.start()
    thread.join()

    assert sys.stderr is stream
