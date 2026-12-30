from typing import assert_type
from unittest.mock import call, patch

import pytest

from mountaineer_billing.backoff import backoff_fn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failures, error, delays",
    [
        (2, TimeoutError, [1, 2]),
        (4, TimeoutError, [1, 2, 4]),
        (1, ValueError, []),
    ],
)
async def test_retry_stops_on_success_exhaustion_or_unhandled_error(
    failures: int,
    error: type[Exception],
    delays: list[int],
) -> None:
    retry = backoff_fn(
        max_tries=4, exceptions=(ConnectionError, TimeoutError), max_jitter=0
    )
    attempts = 0

    def attempt(value: int, delta: int) -> int:
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise error
        return value + delta

    @retry
    def add(value: int, *, delta: int) -> int:
        return attempt(value, delta)

    @retry
    async def add_async(value: int, *, delta: int) -> int:
        return attempt(value, delta)

    assert add.__name__ == "add" and add_async.__name__ == "add_async"
    with patch("mountaineer_billing.backoff.sleep") as sleep:
        if failures == len(delays):
            assert assert_type(add(2, delta=3), int) == 5
        else:
            with pytest.raises(error):
                add(2, delta=3)
        assert sleep.call_args_list == [call(delay) for delay in delays]
        assert attempts == len(delays) + 1
    attempts = 0
    with patch("asyncio.sleep") as sleep_async:
        if failures == len(delays):
            assert assert_type(await add_async(2, delta=3), int) == 5
        else:
            with pytest.raises(error):
                await add_async(2, delta=3)
        assert sleep_async.await_args_list == [call(delay) for delay in delays]
        assert attempts == len(delays) + 1


def test_backoff_requires_an_attempt() -> None:
    with pytest.raises(ValueError, match="max_tries"):
        backoff_fn(max_tries=0)
