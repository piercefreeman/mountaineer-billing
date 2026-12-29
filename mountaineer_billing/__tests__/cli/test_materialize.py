from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from io import StringIO
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import UUID, uuid4

import pytest
from click.testing import CliRunner
from iceaxe import DBConnection
from rich.console import Console
from waymark import bridge

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.cli.main import stripe_sync
from mountaineer_billing.cli.materialize import (
    MAX_PENDING_SUBMISSIONS,
    StripeSyncMaterialize,
)


@pytest.mark.asyncio
async def test_materialize_users_runs_workflow_for_all_local_users_with_customer_ids(
    config: models.AppConfig,
    db_connection: DBConnection,
    user: models.User,
) -> None:
    first_materialized_user = models.User(
        email="first-materialized@example.com",
        hashed_password="testing",
        stripe_customer_id="cus_first",
    )
    second_materialized_user = models.User(
        email="second-materialized@example.com",
        hashed_password="testing",
        stripe_customer_id="cus_second",
    )
    await db_connection.insert([first_materialized_user, second_materialized_user])

    expected_users = sorted(
        [first_materialized_user, second_materialized_user],
        key=lambda candidate: str(candidate.id),
    )

    with patch(
        "mountaineer_billing.cli.materialize.MaterializeSubscriptions.run",
        new=AsyncMock(return_value=None),
    ) as mock_materialize:
        summary = await StripeSyncMaterialize(config=config).materialize_users(
            db_connection
        )

    assert user.stripe_customer_id is None
    assert summary.users_selected == 2
    assert summary.users_enqueued == 2
    assert summary.users_failed == 0
    mock_materialize.assert_has_awaits(
        [
            call(
                stripe_customer_id=materialized_user.stripe_customer_id,
                internal_user_id=materialized_user.id,
                _blocking=False,
            )
            for materialized_user in expected_users
        ],
        any_order=False,
    )


@pytest.mark.asyncio
async def test_materialize_users_continues_after_workflow_failure(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    failed_user = models.User(
        email="failed-materialized@example.com",
        hashed_password="testing",
        stripe_customer_id="cus_fail",
    )
    successful_user = models.User(
        email="successful-materialized@example.com",
        hashed_password="testing",
        stripe_customer_id="cus_success",
    )
    await db_connection.insert([failed_user, successful_user])

    async def mock_run(
        *,
        stripe_customer_id: str,
        internal_user_id: UUID,
        _blocking: bool,
    ) -> None:
        if stripe_customer_id == "cus_fail":
            raise RuntimeError(f"failed for {internal_user_id}")

    with patch(
        "mountaineer_billing.cli.materialize.MaterializeSubscriptions.run",
        new=AsyncMock(side_effect=mock_run),
    ):
        summary = await StripeSyncMaterialize(config=config).materialize_users(
            db_connection
        )

    assert summary.users_selected == 2
    assert summary.users_enqueued == 1
    assert summary.users_failed == 1


@pytest.mark.asyncio
async def test_submissions_overlap_and_wait_only_for_waymark_acceptance(
    config: models.AppConfig,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = [
        models.User(
            email=f"u{i}@example.com",
            hashed_password="test",
            stripe_customer_id=f"cus_{i}",
        )
        for i in range(MAX_PENDING_SUBMISSIONS + 2)
    ]
    await db_connection.insert(users)
    # Waymark normally executes workflows inline under pytest, even with _blocking=False.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("WAYMARK_SKIP_WAIT_FOR_INSTANCE", raising=False)
    pending = 0
    peak = 0
    submitted: list[bytes] = []

    async def accept(payload: bytes) -> bridge.RunInstanceResult:
        nonlocal pending, peak
        submitted.append(payload)
        pending += 1
        peak = max(peak, pending)
        await asyncio.sleep(0)
        pending -= 1
        return bridge.RunInstanceResult("version", str(uuid4()))

    monkeypatch.setattr(bridge, "run_instance", accept)
    with patch.object(bridge, "wait_for_instance") as wait:
        summary = await StripeSyncMaterialize(config).materialize_users(db_connection)

    wait.assert_not_awaited()
    assert peak == MAX_PENDING_SUBMISSIONS
    assert pending == 0
    assert len(submitted) == len(set(submitted)) == len(users)
    assert summary.users_enqueued == len(users)
    assert summary.users_failed == 0


@pytest.mark.asyncio
async def test_materialize_live_progress_estimates_submission_time(
    config: models.AppConfig,
) -> None:
    db = Mock(spec=DBConnection)
    db.exec = AsyncMock(return_value=[(uuid4(), f"cus_{i}") for i in range(3)])
    console = Console(file=StringIO(), force_terminal=True, force_interactive=True)
    now = 0

    async def enqueue(**kwargs: object) -> None:
        nonlocal now
        now += 3
        if now == 6:
            raise RuntimeError("queue unavailable")

    with (
        patch("mountaineer_billing.cli.materialize.monotonic", side_effect=lambda: now),
        patch(
            "mountaineer_billing.cli.materialize.MaterializeSubscriptions.run",
            side_effect=enqueue,
        ),
        patch.object(console, "status") as spinner,
    ):
        await StripeSyncMaterialize(config, console=console).materialize_users(db)

    updates = spinner.return_value.__enter__.return_value.update.call_args_list
    assert [str(update.args[0]) for update in updates] == [
        "Queueing workflows  0/3",
        "Queueing workflows  1/3 · ~6s left",
        "Queueing workflows  2/3 · ~3s left · 1 failed",
        "Queueing workflows  3/3 · 1 failed",
    ]


@pytest.mark.parametrize(
    "customers, expected",
    [
        ([], "✓ Queued 0 workflows"),
        (["cus_ok"], "✓ Queued 1 workflow"),
        (["cus_fail", "cus_ok"], "! Queued 1 workflow"),
    ],
)
def test_materialize_cli_reports_submissions_on_stderr(
    config: models.AppConfig,
    customers: list[str],
    expected: str,
) -> None:
    db = Mock(spec=DBConnection)
    db.exec = AsyncMock(return_value=[(uuid4(), customer) for customer in customers])

    async def with_db(
        *, config: models.AppConfig, handler: Callable[[DBConnection], Awaitable[None]]
    ) -> None:
        await handler(db)

    async def enqueue(
        *,
        stripe_customer_id: str,
        internal_user_id: UUID,
        _blocking: bool,
    ) -> None:
        if stripe_customer_id == "cus_fail":
            raise RuntimeError("[red]offline[/red]")

    with (
        patch(
            "mountaineer_billing.cli.main.load_sync_config", return_value=config
        ) as load,
        patch(
            "mountaineer_billing.cli.main.run_with_db_connection", side_effect=with_db
        ),
        patch(
            "mountaineer_billing.cli.materialize.MaterializeSubscriptions.run",
            side_effect=enqueue,
        ) as submit,
    ):
        result = CliRunner().invoke(
            stripe_sync,
            ["materialize", "--config", "example.config:AppConfig"],
        )

    assert result.exit_code == 0, result.exception
    load.assert_called_once_with("example.config:AppConfig")
    assert result.stdout == ""
    assert expected in result.stderr and "\x1b" not in result.stderr
    assert submit.await_count == len(customers)
    assert all(call.kwargs["_blocking"] is False for call in submit.await_args_list)
    if "cus_fail" in customers:
        assert "[red]offline[/red]" in result.stderr
        assert "1 failed" in result.stderr
        assert "✓" not in result.stderr
