#  Project:   scalo
#  File:      tests/common/scrubbers.py
#  Purpose:   Scrubbers that run one set of grippo's PII checks, for the PII tests
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Build a scrubber that runs the named PII checks and no other layer."""

from scalo.logger.scrub import (
    FieldsConfig,
    LayeredScrubber,
    NationalIdsConfig,
    PiiConfig,
    PiiValidatorsConfig,
    ScrubConfig,
    SecretsConfig,
    build_scrubber,
)


def pii_only(*checks: str) -> LayeredScrubber:
    """Return a scrubber running only ``checks``: ``credit_card``, ``iban``, ``email``, ``phone`` or ``au``."""
    validators = PiiValidatorsConfig(
        credit_card="credit_card" in checks,
        iban="iban" in checks,
        email="email" in checks,
        phone="phone" in checks,
        national_ids=NationalIdsConfig(enabled=["au"] if "au" in checks else []),
    )
    return build_scrubber(
        ScrubConfig(
            secrets=SecretsConfig(enabled=False),
            fields=FieldsConfig(enabled=False),
            pii=PiiConfig(validators=validators),
        )
    )
