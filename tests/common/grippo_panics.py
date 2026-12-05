#  Project:   scalo
#  File:      tests/common/grippo_panics.py
#  Purpose:   Stand-ins for grippo raising a Rust panic
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""grippo.Scrubber stand-ins that raise grippo's PanicError."""

from grippo import PanicError


class PanicsOnBuild:
    """Stands in for grippo.Scrubber when its Rust constructor panics."""

    def __init__(self, *args, **kwargs) -> None:
        raise PanicError("build")


class PanicsOnScrub:
    """Stands in for a grippo.Scrubber that builds and then panics on every scrub."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def scrub_text(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicError("scrub")

    def scrub_value(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicError("scrub")
