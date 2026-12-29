from __future__ import annotations

from asyncio import TaskGroup
from contextlib import nullcontext
from time import monotonic

from iceaxe import DBConnection, column, select
from pydantic import BaseModel
from rich.console import Console
from rich.status import Status
from rich.text import Text

from mountaineer_billing.cli.sync_down import format_duration
from mountaineer_billing.cli.waymark import run_workflow_nonblocking
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.daemons.materialize_subscriptions import (
    MaterializeSubscriptions,
)
from mountaineer_billing.logging import LOGGER

MAX_PENDING_SUBMISSIONS = 8


class MaterializeSyncSummary(BaseModel):
    users_selected: int = 0
    users_enqueued: int = 0
    users_failed: int = 0


class StripeSyncMaterialize:
    def __init__(
        self, config: BillingConfig, *, console: Console | None = None
    ) -> None:
        self.config = config
        self.console = console

    async def materialize_users(
        self,
        db_connection: DBConnection,
    ) -> MaterializeSyncSummary:
        """Wait for Waymark to accept each submission. Workers run the workflows."""
        console = self.console
        started = monotonic()
        loading = "Finding users with Stripe customers"
        if console and not console.is_interactive:
            console.print(loading)
        with (
            console.status(loading, spinner_style="cyan")
            if console and console.is_interactive
            else nullcontext()
        ) as status:
            summary = await self._submit_workflows(db_connection, status)

        if console:
            duration = format_duration(monotonic() - started)
            count = summary.users_enqueued
            message = Text.assemble(
                ("! ", "yellow") if summary.users_failed else ("✓ ", "green"),
                f"Queued {count:,} {'workflow' if count == 1 else 'workflows'}",
                (f" in {duration}", "dim"),
            )
            if summary.users_failed:
                message.append(f" · {summary.users_failed:,} failed", style="yellow")
            console.print(message)
        else:
            LOGGER.info(
                "Queued Stripe materialize sync: %s users enqueued, %s failed",
                summary.users_enqueued,
                summary.users_failed,
            )
        return summary

    async def _submit_workflows(
        self, db: DBConnection, status: Status | None
    ) -> MaterializeSyncSummary:
        console = self.console
        user = self.config.BILLING_MODELS.USER
        rows = await db.exec(
            select((user.id, user.stripe_customer_id))
            .where(column(user.stripe_customer_id).is_not(None))
            .order_by(user.id)
        )
        total = len(rows)
        summary = MaterializeSyncSummary(users_selected=total)
        started = last_update = monotonic()

        def report() -> None:
            nonlocal last_update
            done = summary.users_enqueued + summary.users_failed
            now = monotonic()
            if done and now - last_update < (0.2 if status else 30):
                return
            last_update = now
            message = f"Queueing workflows  {done:,}/{total:,}"
            if done and done < total and now - started >= 2:
                remaining = (now - started) * (total - done) / done
                if remaining >= 1:
                    message += f" · ~{format_duration(remaining)} left"
            if summary.users_failed:
                message += f" · {summary.users_failed:,} failed"
            if status:
                status.update(Text(message))
            elif console:
                console.print(Text(message))
            else:
                LOGGER.info(message)

        # A shared iterator keeps both the number of tasks and in-flight RPCs bounded.
        pending = iter(rows)

        async def submit() -> None:
            for user_id, customer_id in pending:
                try:
                    await run_workflow_nonblocking(
                        MaterializeSubscriptions().run,
                        stripe_customer_id=customer_id,
                        internal_user_id=user_id,
                    )
                except Exception as exc:
                    summary.users_failed += 1
                    message = f"Could not queue user {user_id} / customer {customer_id}: {exc}"
                    if console:
                        console.print(Text(f"! {message}", style="yellow"))
                    else:
                        LOGGER.warning(message)
                else:
                    summary.users_enqueued += 1
                report()

        if total:
            report()
            async with TaskGroup() as group:
                for _ in range(min(total, MAX_PENDING_SUBMISSIONS)):
                    group.create_task(submit())

        return summary


__all__ = [
    "MaterializeSyncSummary",
    "StripeSyncMaterialize",
]
