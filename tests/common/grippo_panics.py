#  Project:   scalo
#  File:      tests/common/grippo_panics.py
#  Purpose:   Stand-ins for grippo raising a Rust panic, as pyo3 surfaces it
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""pyo3's PanicException and grippo.Scrubber stand-ins that raise it."""

PanicException = type("PanicException", (BaseException,), {"__module__": "pyo3_runtime"})


class PanicsOnBuild:
    """Stands in for grippo.Scrubber when its Rust constructor panics."""

    def __init__(self, *args, **kwargs) -> None:
        raise PanicException("build")


class PanicsOnScrub:
    """Stands in for a grippo.Scrubber that builds and then panics on every scrub."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def scrub_text(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicException("scrub")

    def scrub_value(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicException("scrub")
