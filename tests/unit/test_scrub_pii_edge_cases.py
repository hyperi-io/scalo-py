#  Project:   scalo
#  File:      tests/unit/test_scrub_pii_edge_cases.py
#  Purpose:   Edge cases, non-ASCII, thread-safety, cross-validator scrubbing
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Edge cases for grippo's PII checks, through the scrubber the logger builds.

Companion to ``test_scrub_pii_validators.py`` covering corners the
straight-line tests don't reach:

- Multi-byte / non-ASCII content
- Multiple matches per line
- Thread-safety of one scrubber shared by many threads
- Idempotency under repeated application
- Empty / whitespace inputs
"""

import threading

import pytest
from common.scrubbers import pii_only

from scalo.logger.scrub import ScrubConfig, build_scrubber

# ---------------------------------------------------------------------------
# Empty / boundary inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "validator",
    [
        pii_only("credit_card"),
        pii_only("iban"),
        pii_only("email"),
        pii_only("phone"),
    ],
)
class TestEmptyInputs:
    def test_empty_string(self, validator):
        assert validator.scrub("") == ""

    def test_only_whitespace(self, validator):
        text = "   \n\t  "
        assert validator.scrub(text) == text

    def test_only_punctuation(self, validator):
        text = "!@#$%^&*()_+-=[]{}|;':,.<>?/"
        assert validator.scrub(text) == text


# ---------------------------------------------------------------------------
# Multiple matches per line
# ---------------------------------------------------------------------------


class TestMultipleMatches:
    def test_two_emails_both_redacted(self):
        v = pii_only("email")
        out = v.scrub("From: alice@example.com To: bob@example.com")
        assert "alice@example.com" not in out
        assert "bob@example.com" not in out
        assert out.count("[EMAIL_REDACTED]") == 2

    def test_two_credit_cards_both_redacted(self):
        v = pii_only("credit_card")
        # Two valid Luhn cards in one line
        out = v.scrub("Cards: 4111-1111-1111-1111 and 5555-5555-5555-4444")
        assert "4111-1111-1111-1111" not in out
        assert "5555-5555-5555-4444" not in out
        assert out.count("[CREDIT_CARD_REDACTED]") == 2


# ---------------------------------------------------------------------------
# Non-ASCII content
# ---------------------------------------------------------------------------


class TestNonAsciiContent:
    def test_email_with_cjk_neighbouring_text(self):
        v = pii_only("email")
        # CJK text surrounding an ASCII email
        text = "顧客 alice@example.com から連絡"
        out = v.scrub(text)
        assert "alice@example.com" not in out
        # Surrounding CJK preserved byte-for-byte
        assert "顧客" in out
        assert "から連絡" in out

    def test_email_local_part_with_diacritic(self):
        v = pii_only("email")
        out = v.scrub("Sent to françois@example.fr")
        # The whole email should be redacted, including the diacritic
        assert "françois@example.fr" not in out
        assert "[EMAIL_REDACTED]" in out

    def test_rtl_arabic_around_credit_card(self):
        v = pii_only("credit_card")
        # Arabic RTL text doesn't confuse the regex (which works on
        # logical codepoint order)
        text = "العميل دفع 4111-1111-1111-1111 شكراً"
        out = v.scrub(text)
        assert "4111-1111-1111-1111" not in out
        assert "العميل" in out

    def test_emoji_around_match(self):
        v = pii_only("email")
        out = v.scrub("📧 contact alice@example.com 🚀")
        assert "alice@example.com" not in out
        assert "📧" in out
        assert "🚀" in out


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


class TestThreadSafety:
    """Per Scrubber Protocol: instances MUST be thread-safe."""

    def test_concurrent_scrubs_produce_same_output(self):
        v = pii_only("email")
        text = "alice@example.com bob@example.com carol@example.com"
        results: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker():
            try:
                out = v.scrub(text)
                with lock:
                    results.append(out)
            except BaseException as e:
                with lock:
                    errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent errors: {errors}"
        assert len(results) == 20
        # All threads produce the same output
        assert all(r == results[0] for r in results)
        # And all three emails are redacted
        assert results[0].count("[EMAIL_REDACTED]") == 3


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("validator", "text"),
    [
        (pii_only("email"), "alice@example.com bob@example.com"),
        (pii_only("credit_card"), "4111-1111-1111-1111 and 5555555555554444"),
        (pii_only("iban"), "GB82WEST12345698765432"),
    ],
)
class TestIdempotency:
    def test_double_scrub_equals_single_scrub(self, validator, text):
        once = validator.scrub(text)
        twice = validator.scrub(once)
        assert once == twice

    def test_no_progressive_damage(self, validator, text):
        """Repeatedly scrubbing must not introduce new artefacts."""
        result = text
        for _ in range(5):
            result = validator.scrub(result)
        # Same as a single scrub
        assert result == validator.scrub(text)


# ---------------------------------------------------------------------------
# Composite via LayeredScrubber (the production path)
# ---------------------------------------------------------------------------


class TestLayeredCompositionPii:
    def test_every_check_runs_in_one_scrub(self):
        text = "User alice@example.com paid with 4111-1111-1111-1111 to GB82WEST12345698765432"
        out = pii_only("credit_card", "iban", "email", "phone").scrub(text)
        assert "alice@example.com" not in out
        assert "4111-1111-1111-1111" not in out
        assert "GB82WEST12345698765432" not in out

    def test_disabled_master_bypasses_every_check(self):
        text = "alice@example.com 4111-1111-1111-1111"
        assert build_scrubber(ScrubConfig(enabled=False)).scrub(text) == text
