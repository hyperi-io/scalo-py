#  Project:   scalo
#  File:      src/scalo/logger/scrub/__init__.py
#  Purpose:   Public surface for the log scrubber
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""The log scrubber: grippo, configured from a :class:`ScrubConfig`.

Every log message, field and traceback passes through it before a sink writes
it. grippo runs the layers the config turns on:

- secrets: gitleaks' rules, such as AWS keys, GitHub tokens, JWTs and private keys
- credential names: the value under ``password``, ``"token"`` and the like,
  in record fields and in text, URL passwords and bearer tokens
- PII: card numbers, IBANs, emails, phones and AU ABN, ACN, TFN and Medicare numbers

See docs/core-pillars/scrubbing.md.

Public surface:

- :class:`Scrubber` -- the protocol every scrubber satisfies
- :class:`LayeredScrubber` -- grippo configured from a :class:`ScrubConfig`
- :class:`NoOpScrubber` -- passes text through, for tests and dependency injection
- :func:`build_scrubber` -- builds a :class:`LayeredScrubber`
- :class:`ScrubConfig` and its sections, the ``logging.scrub`` schema
- :class:`ScrubMetrics` -- the ``log_scrub_*`` metrics
"""

from .chain import LayeredScrubber, NoOpScrubber
from .config import (
    FieldsConfig,
    LogLevelsConfig,
    NationalIdsConfig,
    PiiConfig,
    PiiValidatorsConfig,
    ScrubConfig,
    SecretsConfig,
)
from .factory import build_scrubber
from .metrics import ScrubMetrics
from .types import Scrubber

__all__ = [
    "FieldsConfig",
    "LayeredScrubber",
    "LogLevelsConfig",
    "NationalIdsConfig",
    "NoOpScrubber",
    "PiiConfig",
    "PiiValidatorsConfig",
    "ScrubConfig",
    "ScrubMetrics",
    "Scrubber",
    "SecretsConfig",
    "build_scrubber",
]
