from typing import assert_type

import pytest

from mountaineer_billing.backoff import backoff_fn


class CustomTestError(Exception):
    """
    Custom exception class for testing.
    """


class AnotherError(Exception):
    """
    Another custom exception class for testing.
    """


@pytest.mark.parametrize(
    "raised_exception, handled_exceptions, expected_attempts",
    [
        (CustomTestError, [CustomTestError], 3),
        (CustomTestError, [AnotherError], 1),
        (AnotherError, [CustomTestError, AnotherError], 3),
    ],
)
@pytest.mark.asyncio
async def test_backoff(
    raised_exception: type[Exception],
    handled_exceptions: list[type[Exception]],
    expected_attempts: int,
) -> None:
    sync_attempts = 0
    async_attempts = 0

    @backoff_fn(
        exceptions=tuple(handled_exceptions),
        max_tries=3,
        start_sleep_time=0,
        max_jitter=0,
    )
    def sync_func() -> None:
        nonlocal sync_attempts
        sync_attempts += 1
        raise raised_exception("Failure")

    @backoff_fn(
        exceptions=tuple(handled_exceptions),
        max_tries=3,
        start_sleep_time=0,
        max_jitter=0,
    )
    async def async_func() -> None:
        nonlocal async_attempts
        async_attempts += 1
        raise raised_exception("Failure")

    with pytest.raises(raised_exception):
        sync_func()
    assert sync_attempts == expected_attempts

    with pytest.raises(raised_exception):
        await async_func()
    assert async_attempts == expected_attempts


@pytest.mark.asyncio
async def test_backoff_preserves_signature_and_result() -> None:
    @backoff_fn(max_tries=1)
    def add(value: int, *, delta: int) -> int:
        return value + delta

    @backoff_fn(max_tries=1)
    async def add_async(value: int, *, delta: int) -> int:
        return value + delta

    assert add.__name__ == "add"
    assert add_async.__name__ == "add_async"
    assert assert_type(add(2, delta=3), int) == 5
    assert assert_type(await add_async(2, delta=3), int) == 5


def test_backoff_requires_an_attempt() -> None:
    with pytest.raises(ValueError, match="max_tries"):
        backoff_fn(max_tries=0)
