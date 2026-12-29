import asyncio
from collections.abc import Callable
from functools import wraps
from inspect import iscoroutinefunction
from random import uniform
from time import sleep
from typing import ParamSpec, TypeVar, cast

P = ParamSpec("P")
R = TypeVar("R")


def backoff_fn(
    *,
    max_tries: int,
    exceptions: tuple[type[Exception], ...] = (Exception,),
    start_sleep_time: float = 1.0,
    factor: int = 2,
    max_jitter: float = 0.5,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Retry a synchronous or asynchronous call with exponential backoff and jitter."""
    if max_tries < 1:
        raise ValueError("max_tries must be positive")

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        if iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> object:
                delay = start_sleep_time
                for _ in range(1, max_tries):
                    try:
                        return await func(*args, **kwargs)
                    except exceptions:
                        await asyncio.sleep(delay + uniform(0, max_jitter))
                        delay *= factor
                return await func(*args, **kwargs)

            return cast(Callable[P, R], async_wrapper)

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            delay = start_sleep_time
            for _ in range(1, max_tries):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    sleep(delay + uniform(0, max_jitter))
                    delay *= factor
            return func(*args, **kwargs)

        return wrapper

    return decorator
