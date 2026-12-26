#  Project:   scalo
#  File:      tests/common/grippo_panics.py
#  Purpose:   Stand-ins for grippo raising a Rust panic
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""grippo.Scrubber and grippo.ScrubRules stand-ins that raise grippo's PanicError."""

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

    def scrub_text_or_none(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicError("scrub")

    def scrub_value(self, *args, **kwargs):
        """Panic, as grippo's Rust code would."""
        raise PanicError("scrub")


class RulesPanicOnScrub:
    """Stands in for grippo.ScrubRules whose policies build and then panic on every scrub."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def policy(self, *args, **kwargs) -> PanicsOnScrub:
        """Return a scrubber that panics on every scrub."""
        return PanicsOnScrub()

    def rules(self) -> list:
        """Return no rules."""
        return []

    def skipped(self) -> list:
        """Return no skipped rules."""
        return []


def clear_credential_caches() -> None:
    """Drop the cached credential rules and scrubbers, so the next call builds through the patched grippo."""
    from scalo.logger import filters

    filters.credential_scrubber.cache_clear()
    filters._credential_rules.cache_clear()
