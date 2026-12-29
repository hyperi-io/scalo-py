#  Project:   scalo
#  File:      src/scalo/logger/scrub/factory.py
#  Purpose:   build_scrubber() -- the logger's scrubber from a ScrubConfig
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Build the logger's :class:`LayeredScrubber` from a :class:`ScrubConfig`."""

import warnings

from .chain import LayeredScrubber
from .config import ScrubConfig
from .metrics import ScrubMetrics
from .types import Scrubber

__all__ = ["build_scrubber"]


def _warn_unimplemented(config: ScrubConfig) -> None:
    """Warn when config enables a knob nothing reads.

    ``entropy_filter`` and the two ``token_efficiency`` flags are reserved and
    run nothing, so an operator who turns one on is told rather than left
    believing an entropy scan runs.
    """
    inert = []
    if config.secrets.entropy_filter:
        inert.append("secrets.entropy_filter")
    if config.secrets.token_efficiency:
        inert.append("secrets.token_efficiency")
    if config.pii.token_efficiency:
        inert.append("pii.token_efficiency")
    if inert:
        warnings.warn(
            f"scrub config enables unimplemented option(s): {', '.join(inert)}. "
            "These are reserved and read by nothing -- no entropy scan or token "
            "cache runs. Scrubbing is unaffected otherwise.",
            UserWarning,
            stacklevel=3,
        )


def build_scrubber(
    config: ScrubConfig | None = None,
    metrics: ScrubMetrics | None = None,
    then: Scrubber | None = None,
) -> LayeredScrubber:
    """Build a :class:`LayeredScrubber` from the config.

    Args:
        config: The scrubber configuration. ``None`` takes
            :class:`ScrubConfig`'s defaults, every layer on.
        metrics: Where the scrubber counts matches and redactions. ``None``, or
            ``config.metrics_enabled`` false, records nothing.
        then: A scrubber of your own, run on the text this one leaves.

    Returns:
        A scrubber ready to call. ``ScrubConfig(enabled=False)`` gives one
        that passes text through and still masks credential field values.

    Raises:
        ValueError: For a ``secrets.patterns`` selector that was removed.

    Example:
        >>> from scalo.logger.scrub import build_scrubber
        >>> build_scrubber().scrub("login password=hunter2")
        'login password=[CREDENTIAL_FIELD_REDACTED]'
    """
    config = config if config is not None else ScrubConfig()
    _warn_unimplemented(config)
    # metrics_enabled=False is the operator's switch for skipping every metric call.
    if not config.metrics_enabled or metrics is None:
        metrics = ScrubMetrics.noop()
    elif metrics._type_cap != config.metrics_type_cardinality_cap:
        # Rebind onto the configured cap: ScrubMetrics defaults to 64.
        metrics = ScrubMetrics.from_manager(
            metrics._backend,
            type_cardinality_cap=config.metrics_type_cardinality_cap,
        )
    return LayeredScrubber(config=config, metrics=metrics, then=then)
