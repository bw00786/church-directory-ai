"""The timing helpers shared by the device links."""

import pytest

from app.services import timing


def test_jitter_only_ever_lengthens_a_wait_and_by_no_more_than_the_fraction(monkeypatch):
    monkeypatch.setattr(timing.random, "random", lambda: 0.0)
    assert timing.jittered(2.0, 0.25) == 2.0
    monkeypatch.setattr(timing.random, "random", lambda: 0.999)
    assert 2.0 < timing.jittered(2.0, 0.25) < 2.5


@pytest.mark.parametrize(
    "now,then,expected",
    [(10.0, None, None), (10.0, 4.04, 6.0), (10.0, 10.0, 0.0)],
)
def test_age_is_none_for_something_that_never_happened(now, then, expected):
    assert timing.age(now, then) == expected
    assert timing.age(10.0, 9.8766, 3) == 0.123


@pytest.mark.parametrize(
    "now,deadline,expected",
    [(10.0, None, None), (10.0, 12.46, 2.5), (10.0, 8.0, 0.0)],
)
def test_remaining_is_never_negative(now, deadline, expected):
    assert timing.remaining(now, deadline) == expected
