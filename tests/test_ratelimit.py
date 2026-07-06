"""Slice 6 unit tests: in-process sliding-window RPM limiter."""

from switchboard.ratelimit import WINDOW_SECONDS, RateLimiter


def test_allows_up_to_the_limit_then_rejects():
    limiter = RateLimiter()
    assert limiter.allow("k", 2, now=0.0) is True
    assert limiter.allow("k", 2, now=0.1) is True
    assert limiter.allow("k", 2, now=0.2) is False


def test_rejected_request_does_not_consume_a_slot():
    limiter = RateLimiter()
    limiter.allow("k", 1, now=0.0)
    limiter.allow("k", 1, now=0.1)  # rejected
    # Once the first event ages out, exactly one slot frees up.
    assert limiter.allow("k", 1, now=WINDOW_SECONDS + 0.01) is True


def test_window_slides_forward():
    limiter = RateLimiter()
    assert limiter.allow("k", 1, now=0.0) is True
    assert limiter.allow("k", 1, now=30.0) is False
    # 60s after the first request, the window has slid past it.
    assert limiter.allow("k", 1, now=61.0) is True


def test_keys_are_independent():
    limiter = RateLimiter()
    assert limiter.allow("a", 1, now=0.0) is True
    assert limiter.allow("b", 1, now=0.0) is True
    assert limiter.allow("a", 1, now=0.0) is False
