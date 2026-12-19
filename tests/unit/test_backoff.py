# Project:   scalo
# File:      tests/unit/test_backoff.py
# Purpose:   scalo.backoff schedules, hints and Retry-After parsing, case for case with scalo-rs
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The backoff schedule, the hinted wait and Retry-After parsing, with scalo-rs's tables."""

import itertools

import pytest

from scalo.backoff import Backoff, hinted_delay, parse_retry_after


@pytest.mark.parametrize(
    ("failures", "least", "most"),
    [
        (1, 0.08, 0.12),
        (2, 0.16, 0.24),
        (3, 0.32, 0.48),
        (4, 0.4, 0.5),
        (1_000, 0.4, 0.5),
        (0, 0.08, 0.12),
        (-3, 0.08, 0.12),
    ],
)
def test_the_wait_doubles_to_the_ceiling_within_the_jitter_band(failures, least, most):
    schedule = Backoff(0.1, 0.5)
    for _ in range(200):
        assert least <= schedule.delay(failures) <= most


def test_delays_walk_the_schedule_without_end_until_sliced():
    schedule = Backoff(0.1, 0.5)
    waits = list(itertools.islice(schedule.delays(), 1_000))
    assert len(waits) == 1_000
    assert 0.08 <= waits[0] <= 0.12
    assert all(0.4 <= wait <= 0.5 for wait in waits[3:])


@pytest.mark.parametrize(
    ("hint", "wait"),
    [
        pytest.param(5.0, 5.0, id="under the ceiling"),
        pytest.param(30.0, 30.0, id="at the ceiling"),
        pytest.param(86_400.0, 30.0, id="over the ceiling"),
        pytest.param(0.0, 0.0, id="zero"),
        pytest.param(-1.0, 0.0, id="negative"),
    ],
)
def test_a_hint_replaces_the_schedule_up_to_the_ceiling(hint, wait):
    assert Backoff(0.1, 30.0).next_delay(7, retry_after=hint) == wait


def test_no_hint_takes_the_schedule():
    assert 0.08 <= Backoff(0.1, 30.0).next_delay(1) <= 0.12


@pytest.mark.parametrize(
    ("advertised", "candidate", "wait"),
    [
        pytest.param(5.0, 1.0, 5.0, id="hint under the cap"),
        pytest.param(86_400.0, 1.0, 30.0, id="hint over the cap"),
        pytest.param(None, 2.0, 2.0, id="no hint"),
        pytest.param(5.0, None, None, id="budget spent, hinted"),
        pytest.param(None, None, None, id="budget spent"),
    ],
)
def test_a_hinted_delay_paces_a_granted_attempt_and_never_grants_one(advertised, candidate, wait):
    assert hinted_delay(advertised, candidate, 30.0) == wait


@pytest.mark.parametrize(
    ("header", "wait"),
    [
        pytest.param("120", 120.0, id="seconds"),
        pytest.param(" 3 ", 3.0, id="padded"),
        pytest.param("0", 0.0, id="zero"),
        pytest.param("Wed, 21 Oct 2015 07:28:00 GMT", 0.0, id="past http date"),
        pytest.param("-5", None, id="negative"),
        pytest.param("1.5", None, id="fraction"),
        pytest.param("", None, id="empty"),
        pytest.param("Wed, 32 Oct 2015 07:28:00 GMT", None, id="not a date"),
    ],
)
def test_retry_after_parses_delta_seconds_and_http_dates(header, wait):
    assert parse_retry_after(header) == wait


@pytest.mark.parametrize(("base", "ceiling"), [(-0.1, 1.0), (2.0, 1.0)])
def test_a_schedule_outside_zero_to_ceiling_is_refused(base, ceiling):
    with pytest.raises(ValueError, match="0 <= base <= max"):
        Backoff(base, ceiling)


def test_transient_matches_scalo_rs():
    assert (Backoff.TRANSIENT.base, Backoff.TRANSIENT.max) == (0.1, 2.0)
