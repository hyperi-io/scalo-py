#  Project:   scalo
#  File:      tests/unit/test_scrub_pii_validators.py
#  Purpose:   Tests for grippo's PII checks (strong-structural + context-required)
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""grippo's PII checks -- card, IBAN, email, phone -- one at a time, through the scrubber the logger builds."""

import pytest
from common.scrubbers import pii_only

# ---------------------------------------------------------------------------
# Strong-structural: CC, IBAN, email, phone
# ---------------------------------------------------------------------------


class TestCreditCard:
    def setup_method(self):
        self.v = pii_only("credit_card")

    def test_valid_visa(self):
        # Canonical Visa test card 4111-1111-1111-1111 (Luhn passes)
        out = self.v.scrub("Charged 4111-1111-1111-1111 today")
        assert "4111-1111-1111-1111" not in out
        assert "[CREDIT_CARD_REDACTED]" in out

    def test_valid_mastercard_no_separators(self):
        out = self.v.scrub("card 5555555555554444 expires soon")
        assert "5555555555554444" not in out

    def test_valid_amex_15_digits(self):
        # Amex test card 378282246310005 (15 digits, Luhn valid)
        out = self.v.scrub("amex 3782 822463 10005 used")
        assert "3782 822463 10005" not in out

    def test_invalid_luhn_passes_through(self):
        # Same shape, wrong Luhn -- should NOT redact
        text = "Not a card 4111-1111-1111-1112"
        assert self.v.scrub(text) == text

    def test_no_card_in_text(self):
        text = "Just some random log line with no card numbers"
        assert self.v.scrub(text) == text

    def test_fires_without_keyword(self):
        # Strong-structural -- no need for "card=" or similar context
        text = "4111 1111 1111 1111"
        assert "[CREDIT_CARD_REDACTED]" in self.v.scrub(text)


class TestIban:
    def setup_method(self):
        self.v = pii_only("iban")

    def test_valid_gb_iban(self):
        # GB82 WEST 1234 5698 7654 32 -- canonical example
        out = self.v.scrub("Wire to GB82WEST12345698765432 today")
        assert "GB82WEST12345698765432" not in out
        assert "[IBAN_REDACTED]" in out

    def test_valid_de_iban_with_spaces(self):
        out = self.v.scrub("DE89 3704 0044 0532 0130 00 received")
        # The IBAN value should not appear in the output
        assert "DE89370400440532013000" not in out.replace(" ", "")

    def test_invalid_checksum_passes_through(self):
        # GB82 with one digit changed -- fails mod-97
        text = "Not an IBAN: GB82WEST12345698765431"
        assert self.v.scrub(text) == text


class TestEmail:
    def setup_method(self):
        self.v = pii_only("email")

    def test_basic_email(self):
        out = self.v.scrub("contact alice@example.com please")
        assert "alice@example.com" not in out
        assert "[EMAIL_REDACTED]" in out

    def test_email_with_plus_addressing(self):
        out = self.v.scrub("alice+work@example.com bounced")
        assert "alice+work@example.com" not in out

    def test_non_ascii_email(self):
        # IDN-like -- Unicode local + ASCII domain
        out = self.v.scrub("Sent to françois@example.fr")
        assert "françois@example.fr" not in out

    def test_no_at_no_match(self):
        text = "no email here"
        assert self.v.scrub(text) == text

    def test_fires_without_keyword(self):
        text = "alice@example.com"
        assert "[EMAIL_REDACTED]" in self.v.scrub(text)

    @pytest.mark.parametrize(
        "text",
        [
            "memory peak: 1.8 GiB (/sys/fs/cgroup/user.slice/user-1001.slice/user@1001.service/app.slice/x.scope)",
            "Started getty@tty1.service and dbus@system.socket",
        ],
        ids=["cgroup-path", "unit-names"],
    )
    def test_a_systemd_unit_is_not_an_email(self, text):
        """grippo 0.2.2 reads user@1001.service as a systemd unit, in the email check and the default scrub."""
        from scalo.logger.scrub import LayeredScrubber

        assert self.v.scrub(text) == text
        assert LayeredScrubber().scrub(text) == text


class TestPhone:
    def setup_method(self):
        self.v = pii_only("phone")

    def test_valid_international(self):
        # +1 (US) -- canonical test number
        out = self.v.scrub("Call +1 415 555 2671")
        assert "[PHONE_REDACTED]" in out

    def test_invalid_short_run_passes_through(self):
        # Too few digits for a real phone number
        text = "Random 123"
        assert self.v.scrub(text) == text

    def test_fires_without_keyword(self):
        out = self.v.scrub("+14155552671")
        assert "[PHONE_REDACTED]" in out


# ---------------------------------------------------------------------------
# Combined: multiple validators compose into a scrubbing pipeline
# ---------------------------------------------------------------------------


class TestCompositeScrubbing:
    """Every check runs in one scrub."""

    def test_email_and_card_in_same_line(self):
        text = "Alice (alice@example.com) paid by 4111-1111-1111-1111"
        out = pii_only("credit_card", "email").scrub(text)
        assert "alice@example.com" not in out
        assert "4111-1111-1111-1111" not in out
        assert "[EMAIL_REDACTED]" in out
        assert "[CREDIT_CARD_REDACTED]" in out

    def test_idempotent(self):
        # Applying the scrubber twice doesn't produce different output
        email = pii_only("email")
        text = "alice@example.com"
        once = email.scrub(text)
        twice = email.scrub(once)
        assert once == twice
