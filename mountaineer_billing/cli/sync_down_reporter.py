from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from types import TracebackType
from typing import Protocol

from rich.console import Console
from rich.progress import (
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text

from mountaineer_billing.logging import LOGGER


def format_duration(seconds: float) -> str:
    if seconds < 1:
        return "<1s"
    rounded_seconds = round(seconds)
    hours, remainder = divmod(rounded_seconds, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}h{minutes:02d}m{remaining_seconds:02d}s"
    if minutes:
        return f"{minutes}m{remaining_seconds:02d}s"
    return f"{remaining_seconds}s"


class SyncDownReporter(Protocol):
    """Shared reporter interface for Stripe sync-down progress updates."""

    def start_sync(self, *, api_version: str | None) -> None: ...

    def start_endpoint(self, *, object_type: str) -> None: ...

    def update_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None: ...

    def complete_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None: ...

    def queue_materialization(
        self, *, customer_count: int
    ) -> Callable[[int], None] | None: ...

    def complete_sync(
        self,
        *,
        elapsed_seconds: float,
        total_synced: int,
        price_mappings_upserted: int,
        customers_enqueued: int,
    ) -> None: ...

    def warning(self, message: str, *args: object) -> None: ...


class LoggingSyncDownReporter:
    """Fallback reporter for `StripeSyncDown.sync_objects()` outside the Rich CLI path.

    This is the default when a caller invokes `sync_objects()` without injecting a
    reporter, which is the behavior used by tests and any programmatic or
    non-interactive entrypoints that want ordinary structured log lines instead of
    the `billing-sync down` terminal progress UI.
    """

    def start_sync(self, *, api_version: str | None) -> None:
        LOGGER.info(
            "Starting Stripe sync down using API version %s",
            api_version,
        )

    def start_endpoint(self, *, object_type: str) -> None:
        LOGGER.info("Syncing Stripe %s objects", object_type)

    def update_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None:
        LOGGER.info(
            "Stripe %s sync progress: %s objects synced in %s at %.1f objects/sec",
            object_type,
            synced_count,
            format_duration(elapsed_seconds),
            objects_per_second,
        )

    def complete_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None:
        LOGGER.info(
            "Synced %s Stripe %s objects in %s at %.1f objects/sec",
            synced_count,
            object_type,
            format_duration(elapsed_seconds),
            objects_per_second,
        )

    def queue_materialization(self, *, customer_count: int) -> None:
        LOGGER.info(
            "Queueing subscription materialization for %s customers",
            customer_count,
        )

    def complete_sync(
        self,
        *,
        elapsed_seconds: float,
        total_synced: int,
        price_mappings_upserted: int,
        customers_enqueued: int,
    ) -> None:
        LOGGER.info(
            "Completed Stripe sync down in %s: %s Stripe objects synced, %s price mappings upserted, %s customers enqueued",
            format_duration(elapsed_seconds),
            total_synced,
            price_mappings_upserted,
            customers_enqueued,
        )

    def warning(self, message: str, *args: object) -> None:
        LOGGER.warning(message, *args)


class RichSyncDownReporter(AbstractContextManager["RichSyncDownReporter"]):
    """Terminal progress reporter for the interactive `billing-sync down` command."""

    def __init__(self, *, console: Console | None = None) -> None:
        self.console = console or Console(stderr=True)
        self.progress = Progress(
            SpinnerColumn(style="cyan"),
            TextColumn("{task.description}", markup=False),
            TextColumn("{task.fields[detail]}", style="dim", markup=False),
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
            refresh_per_second=8,
            disable=not self.console.is_interactive,
        )
        self.task = self.progress.add_task(
            "", total=None, start=False, visible=False, detail=""
        )
        self.skipped = 0

    def __enter__(self) -> RichSyncDownReporter:
        self.progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.console.is_interactive:
            self.progress.stop()

    def start_sync(self, *, api_version: str | None) -> None:
        self.skipped = 0
        self.console.print(
            Text.assemble("Syncing Stripe", (f"  API {api_version}", "dim"))
        )

    def start_endpoint(self, *, object_type: str) -> None:
        self.progress.reset(
            self.task, visible=True, description=f"Syncing {object_type}", detail=""
        )

    def update_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None:
        detail = f"{synced_count:,} synced · {objects_per_second:.1f}/s"
        if self.console.is_interactive:
            self.progress.update(self.task, detail=detail)
        else:
            self.console.print(
                Text(f"  {object_type}  {detail} · {format_duration(elapsed_seconds)}")
            )

    def complete_endpoint(
        self,
        *,
        object_type: str,
        synced_count: int,
        elapsed_seconds: float,
        objects_per_second: float,
    ) -> None:
        self.progress.update(self.task, visible=False, refresh=True)
        detail = f"{synced_count:,} synced"
        if synced_count and elapsed_seconds >= 1:
            detail += f" · {objects_per_second:.1f}/s"
        self.console.print(
            Text.assemble(
                ("✓ ", "green"),
                object_type,
                (f"  {detail} · {format_duration(elapsed_seconds)}", "dim"),
            )
        )

    def queue_materialization(
        self, *, customer_count: int
    ) -> Callable[[int], None] | None:
        if not self.console.is_interactive:
            self.console.print(
                Text(f"Queueing workflows for {customer_count:,} customers")
            )
            return None
        self.progress.reset(
            self.task,
            visible=True,
            description="Queueing workflows",
            detail=f"0/{customer_count:,}",
        )

        def update(attempted: int) -> None:
            self.progress.update(self.task, detail=f"{attempted:,}/{customer_count:,}")

        return update

    def complete_sync(
        self,
        *,
        elapsed_seconds: float,
        total_synced: int,
        price_mappings_upserted: int,
        customers_enqueued: int,
    ) -> None:
        self.progress.update(self.task, visible=False, refresh=True)
        message = Text.assemble(
            ("! ", "yellow") if self.skipped else ("✓ ", "green"),
            f"Synced {total_synced:,} objects in {format_duration(elapsed_seconds)}",
            (
                f" · {price_mappings_upserted:,} price mappings · {customers_enqueued:,} workflows queued",
                "dim",
            ),
        )
        if self.skipped:
            message.append(f" · {self.skipped:,} skipped", style="yellow")
        self.console.print(message)

    def warning(self, message: str, *args: object) -> None:
        self.skipped += 1
        detail = message % args if args else message
        self.console.print(Text(f"! {detail}", style="yellow"))


__all__ = [
    "LoggingSyncDownReporter",
    "RichSyncDownReporter",
    "SyncDownReporter",
]
