from __future__ import annotations

from dataclasses import replace
from datetime import date
from unittest.mock import MagicMock, call

import pytest

from account_automation.models import (
    InvalidRow,
    ProcessingResult,
    RowUpdate,
    SheetRow,
    Status,
)
from account_automation.orchestrator import run
from account_automation.repositories._sheet_mapping import (
    parse_record,
    parse_sheet_row,
    serialize_row_update,
)

SHEET_ROW = {
    "使用者名稱": "test_user",
    "Email": "test@example.com",
    "使用時間": "一個月",
    "vCPU 數量": "2",
    "ExpiryDate": "2026-03-25",
}


class FakeRepo:
    def __init__(self, rows: tuple[SheetRow | InvalidRow, ...]) -> None:
        self._rows = rows
        self.writes: list[RowUpdate] = []

    def read_all_rows(self) -> tuple[SheetRow | InvalidRow, ...]:
        return self._rows

    def write_row_update(self, update: RowUpdate) -> None:
        self.writes.append(update)


def test_run_happy_path_writes_successful_update(make_row, make_config, mocker) -> None:
    row = make_row(status=Status.APPROVED)
    config = make_config()
    expected_result = ProcessingResult(
        row=row,
        update=RowUpdate(row_number=row.row_number, status=Status.ACTIVE),
        success=True,
        message="",
    )
    processor = MagicMock(return_value=expected_result)
    repo = FakeRepo((row,))

    get_processor = mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=processor,
    )

    outcome = run(config, repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    get_processor.assert_called_once_with(Status.APPROVED)
    processor.assert_called_once()
    assert outcome.results == (expected_result,)
    assert outcome.invalid == ()
    assert repo.writes == [expected_result.update]


def test_run_skips_and_reports_invalid_actionable_row(make_row, make_config, mocker) -> None:
    bad_row = make_row(row_number=2, username="bad username", status=Status.APPROVED)
    good_row = make_row(row_number=3, username="good_user", status=Status.ACTIVE)
    good_result = ProcessingResult(row=good_row, update=None, success=True, message="")
    processor = MagicMock(return_value=good_result)
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=processor,
    )
    repo = FakeRepo((bad_row, good_row))

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    processor.assert_called_once()
    assert processor.call_args.args[0] is good_row
    assert outcome.results == (good_result,)
    assert outcome.invalid == (
        InvalidRow(
            row_number=2,
            username="bad username",
            status=Status.APPROVED,
            reason="Invalid username",
        ),
    )
    assert repo.writes == []


@pytest.mark.parametrize("status", [None, Status.DELETED, Status.EXPIRED])
def test_run_ignores_invalid_data_on_rows_it_would_not_act_on(
    make_row, make_config, status: Status | None
) -> None:
    # Junk in a row with no status or no processor (finished/archived rows)
    # must not count against every future run.
    row = make_row(username="bad username", duration_raw="forever", status=status)

    outcome = run(make_config(), FakeRepo((row,)), MagicMock(), MagicMock())

    assert outcome.results == ()
    assert outcome.invalid == ()


def test_run_reports_unparseable_actionable_row_with_row_number(
    make_config, mocker, production_logging
) -> None:
    unparseable = InvalidRow(
        row_number=9,
        username="carol",
        status=Status.ACTIVE,
        reason="ValueError: Non-numeric value '8 cores' in column vCPU 數量",
    )
    processor = MagicMock()
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=processor,
    )

    outcome = run(make_config(), FakeRepo((unparseable,)), MagicMock(), MagicMock())

    processor.assert_not_called()
    assert outcome.invalid == (unparseable,)
    err = production_logging.getvalue()
    assert "[WARNING]" in err
    assert "row_number=9" in err
    assert "Non-numeric value '8 cores'" in err


def test_run_ignores_unparseable_row_without_actionable_status(make_config) -> None:
    unparseable = InvalidRow(row_number=9, username="carol", status=None, reason="bad date")

    outcome = run(make_config(), FakeRepo((unparseable,)), MagicMock(), MagicMock())

    assert outcome.invalid == ()


def test_run_continues_when_processor_raises(make_row, make_config, mocker) -> None:
    approved_row = make_row(row_number=2, username="approved_user", status=Status.APPROVED)
    active_row = make_row(row_number=3, username="active_user", status=Status.ACTIVE)
    repo = FakeRepo((approved_row, active_row))
    successful_result = ProcessingResult(
        row=active_row,
        update=RowUpdate(row_number=active_row.row_number, status=Status.EXPIRING),
        success=True,
        message="",
    )

    def failing_processor(*args: object) -> ProcessingResult:
        raise RuntimeError("processor exploded")

    successful_processor = MagicMock(return_value=successful_result)
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        side_effect=lambda status: (
            failing_processor if status == Status.APPROVED else successful_processor
        ),
    )

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert outcome.results == (
        ProcessingResult(
            row=approved_row,
            update=None,
            success=False,
            message="processor exploded",
        ),
        successful_result,
    )
    successful_processor.assert_called_once()
    assert repo.writes == [successful_result.update]


def test_run_continues_when_write_fails(make_row, make_config, mocker) -> None:
    failing_row = make_row(row_number=2, username="renew_user", status=Status.RENEWAL)
    ok_row = make_row(row_number=3, username="active_user", status=Status.ACTIVE)
    failing_result = ProcessingResult(
        row=failing_row,
        update=RowUpdate(row_number=failing_row.row_number, status=Status.ACTIVE),
        success=True,
        message="",
    )
    ok_result = ProcessingResult(
        row=ok_row,
        update=RowUpdate(row_number=ok_row.row_number, status=Status.EXPIRING),
        success=True,
        message="",
    )

    class FlakyRepo(FakeRepo):
        def write_row_update(self, update: RowUpdate) -> None:
            if update.row_number == failing_row.row_number:
                raise RuntimeError("sheet unavailable")
            super().write_row_update(update)

    repo = FlakyRepo((failing_row, ok_row))
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        side_effect=lambda status: MagicMock(
            return_value=failing_result if status == Status.RENEWAL else ok_result
        ),
    )

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert outcome.results[0].success is False
    assert "Sheet write failed" in outcome.results[0].message
    assert outcome.results[1] == ok_result
    assert repo.writes == [ok_result.update]


def test_run_skips_status_without_registered_processor(
    make_row, make_config, mocker
) -> None:
    row = make_row(status=Status.DELETED)
    repo = FakeRepo((row,))
    get_processor = mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=None,
    )

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    get_processor.assert_called_once_with(Status.DELETED)
    assert outcome.results == ()
    assert repo.writes == []


def test_run_does_not_write_updates_in_dry_run(make_row, make_config, mocker) -> None:
    row = make_row(status=Status.APPROVED)
    config = replace(make_config(), dry_run=True)
    expected_result = ProcessingResult(
        row=row,
        update=RowUpdate(row_number=row.row_number, status=Status.ACTIVE),
        success=True,
        message="",
    )
    processor = MagicMock(return_value=expected_result)
    repo = FakeRepo((row,))

    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=processor,
    )

    outcome = run(config, repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    processor.assert_called_once()
    assert outcome.results == (expected_result,)
    assert repo.writes == []


def test_run_pending_delete_sets_delete_preview_sent_at(
    make_row, make_config, mocker
) -> None:
    row = make_row(status=Status.PENDING_DELETE)
    config = make_config(admin_email="admin@example.com")
    repo = FakeRepo((row,))
    openstack = MagicMock()
    email = MagicMock()
    openstack.preview_delete.return_value = MagicMock()

    from account_automation.processors import pending_delete

    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=pending_delete.process,
    )

    outcome = run(config, repo, openstack, email, today=date(2026, 3, 25))

    assert len(outcome.results) == 1
    assert outcome.results[0].success is True
    assert outcome.results[0].update is not None
    assert outcome.results[0].update.delete_preview_sent_at == date(2026, 3, 25)
    assert len(repo.writes) == 1
    assert repo.writes[0].delete_preview_sent_at == date(2026, 3, 25)


def test_run_logs_redacted_reason_when_processor_raises(
    make_row, make_config, mocker, production_logging
) -> None:
    row = make_row(row_number=7, username="alice", status=Status.APPROVED)

    def failing_processor(*args: object) -> ProcessingResult:
        raise RuntimeError("keystone refused password=hunter2secret")

    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=failing_processor,
    )

    run(make_config(), FakeRepo((row,)), MagicMock(), MagicMock(), today=date(2026, 3, 25))

    err = production_logging.getvalue()
    assert "row_number=7" in err
    assert "RuntimeError: keystone refused password=[REDACTED]" in err
    assert "hunter2secret" not in err


def test_run_logs_sanitized_reason_when_processor_returns_failure(
    make_row, make_config, mocker, production_logging
) -> None:
    row = make_row(row_number=7, username="alice", status=Status.READY_TO_DELETE)
    failure = ProcessingResult.failure(row, "volumes remain near gAAAAABnotarealtoken1234567890")
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=MagicMock(return_value=failure),
    )

    run(make_config(), FakeRepo((row,)), MagicMock(), MagicMock(), today=date(2026, 3, 25))

    err = production_logging.getvalue()
    assert "[ERROR]" in err
    assert "row_number=7 username=alice" in err
    assert "error=volumes remain near [REDACTED]" in err
    assert "notarealtoken" not in err


def test_run_logs_redacted_reason_without_traceback_when_write_fails(
    make_row, make_config, mocker, production_logging
) -> None:
    row = make_row(status=Status.RENEWAL)
    result = ProcessingResult(
        row=row,
        update=RowUpdate(row_number=row.row_number, status=Status.ACTIVE),
        success=True,
        message="",
    )

    class BrokenRepo(FakeRepo):
        def write_row_update(self, update: RowUpdate) -> None:
            raise RuntimeError("sheet said token=not-a-real-token")

    mocker.patch(
        "account_automation.orchestrator.registry.get_processor",
        return_value=MagicMock(return_value=result),
    )

    run(make_config(), BrokenRepo((row,)), MagicMock(), MagicMock(), today=date(2026, 3, 25))

    err = production_logging.getvalue()
    assert "RuntimeError: sheet said token=[REDACTED]" in err
    assert "not-a-real-token" not in err
    # One line per row failure, not a traceback.
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("overrides", "expected_update"),
    [
        # Typed by hand to cancel a deletion; expired has no processor.
        ({"status": Status.EXPIRED}, None),
        ({"status": Status.EXPIRING, "expiry_email_sent_at": date(2026, 3, 20)}, None),
        ({"status": Status.ACTIVE, "expiry_date": date(2026, 5, 15)}, None),
        (
            {"status": Status.ACTIVE, "expiry_date": date(2026, 4, 1)},
            RowUpdate(
                row_number=2, status=Status.EXPIRING, expiry_email_sent_at=date(2026, 3, 25)
            ),
        ),
        (
            {
                "status": Status.ACTIVE,
                "expiry_date": date(2026, 4, 1),
                "expiry_email_sent_at": date(2026, 3, 20),
            },
            RowUpdate(row_number=2, status=Status.EXPIRING),
        ),
        (
            {"status": Status.APPROVED},
            RowUpdate(row_number=2, status=Status.ACTIVE, expiry_date=date(2026, 4, 25)),
        ),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_run_clears_stale_delete_preview(
    make_row,
    make_config,
    overrides: dict[str, object],
    expected_update: RowUpdate | None,
    dry_run: bool,
) -> None:
    row = make_row(delete_preview_sent_at=date(2026, 3, 1), **overrides)
    repo = FakeRepo((row,))
    openstack = MagicMock()
    openstack.account_exists.return_value = False

    outcome = run(
        make_config(dry_run=dry_run), repo, openstack, MagicMock(), today=date(2026, 3, 25)
    )

    # The clear alone is not a processed row, so expired has no result.
    assert outcome.results == (
        ()
        if row.status == Status.EXPIRED
        else (ProcessingResult(row=row, update=expected_update, success=True, message=""),)
    )
    clear = RowUpdate(row_number=2, clear_delete_preview_sent_at=True)
    expected_writes = [clear] if expected_update is None else [clear, expected_update]
    assert repo.writes == ([] if dry_run else expected_writes)


@pytest.mark.parametrize(
    "status", [Status.PENDING_DELETE, Status.READY_TO_DELETE, Status.DELETED]
)
def test_run_keeps_delete_preview_date_in_the_deletion_flow(
    make_row, make_config, status: Status
) -> None:
    row = make_row(status=status, delete_preview_sent_at=date(2026, 3, 24))
    repo = FakeRepo((row,))

    run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert repo.writes == []


def test_run_keeps_delete_preview_date_when_the_purge_completes(make_row, make_config) -> None:
    row = make_row(status=Status.READY_TO_DELETE, delete_preview_sent_at=date(2026, 3, 1))
    repo = FakeRepo((row,))

    run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert repo.writes == [RowUpdate(row_number=2, status=Status.DELETED)]


@pytest.mark.parametrize("write_fails", [False, True])
@pytest.mark.parametrize("raises", [False, True])
def test_run_clears_stale_delete_preview_of_a_failed_row(
    make_row, make_config, mocker, production_logging, raises: bool, write_fails: bool
) -> None:
    row = make_row(status=Status.EXPIRING, delete_preview_sent_at=date(2026, 3, 1))
    failure = ProcessingResult.failure(row, "keystone down")
    processor = MagicMock(
        return_value=failure, side_effect=RuntimeError("keystone down") if raises else None
    )
    mocker.patch(
        "account_automation.orchestrator.registry.get_processor", return_value=processor
    )
    repo = MagicMock()
    repo.read_all_rows.return_value = (row,)
    repo.write_row_update.side_effect = RuntimeError("sheet down") if write_fails else None

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    repo.write_row_update.assert_called_once_with(
        RowUpdate(row_number=2, clear_delete_preview_sent_at=True)
    )
    # Exactly one failure either way; a failed clear keeps the processor from running.
    assert processor.call_count == (0 if write_fails else 1)
    assert outcome.results == (
        ProcessingResult.failure(row, "Sheet write failed: sheet down") if write_fails else failure,
    )
    assert ("sheet down" in production_logging.getvalue()) is write_fails


def test_run_reports_a_failed_clear_on_a_row_without_processor(make_row, make_config) -> None:
    row = make_row(status=Status.EXPIRED, delete_preview_sent_at=date(2026, 3, 1))
    repo = MagicMock()
    repo.read_all_rows.return_value = (row,)
    repo.write_row_update.side_effect = RuntimeError("sheet down")

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert outcome.results == (
        ProcessingResult.failure(row, "Sheet write failed: sheet down"),
    )


@pytest.mark.parametrize(
    ("cells", "reported"),
    [
        ({"Status": "active", "Email": "nope"}, 1),
        ({"Status": "active", "vCPU 數量": "8 cores"}, 1),
        ({"Status": "active", "DeletePreviewSentAt": "last week"}, 1),
        # No processor, so never reported as invalid.
        ({"Status": "expired", "Email": "nope"}, 0),
        ({"Status": "expired", "vCPU 數量": "8 cores"}, 0),
        ({"Status": ""}, 0),
        ({"Status": "", "vCPU 數量": "8 cores"}, 0),
        ({"Status": "rejected"}, 0),
        ({"Status": "rejected", "vCPU 數量": "8 cores"}, 0),
    ],
)
@pytest.mark.parametrize("mode", ["normal", "dry-run", "write-fails"])
def test_run_clears_stale_delete_preview_of_rows_it_does_not_process(
    make_config, cells: dict[str, str], reported: int, mode: str
) -> None:
    row = parse_record({**SHEET_ROW, "DeletePreviewSentAt": "2026-03-01", **cells}, row_number=2)
    repo = MagicMock()
    repo.read_all_rows.return_value = (row,)
    repo.write_row_update.side_effect = RuntimeError("sheet down") if mode == "write-fails" else None
    openstack = MagicMock()
    email = MagicMock()

    outcome = run(
        make_config(dry_run=mode == "dry-run"), repo, openstack, email, today=date(2026, 3, 25)
    )

    clear = RowUpdate(row_number=2, clear_delete_preview_sent_at=True)
    assert repo.write_row_update.call_args_list == ([] if mode == "dry-run" else [call(clear)])
    assert len(outcome.invalid) == reported
    # Only a failed clear counts; a successful one is not a processed row.
    assert outcome.results == (
        (ProcessingResult.failure(row, "Sheet write failed: sheet down"),)
        if mode == "write-fails"
        else ()
    )
    assert openstack.mock_calls == email.mock_calls == []


@pytest.mark.parametrize(
    ("status", "reported"), [("pending_delete", 1), ("ready_to_delete", 1), ("deleted", 0)]
)
def test_run_keeps_delete_preview_date_of_an_invalid_row_in_the_deletion_flow(
    make_config, status: str, reported: int
) -> None:
    row = parse_record(
        {**SHEET_ROW, "Status": status, "vCPU 數量": "8 cores", "DeletePreviewSentAt": "2026-03-01"},
        row_number=2,
    )
    repo = FakeRepo((row,))

    outcome = run(make_config(), repo, MagicMock(), MagicMock(), today=date(2026, 3, 25))

    assert repo.writes == []
    assert len(outcome.invalid) == reported


@pytest.mark.parametrize(
    "cancelled_with",
    [
        {"Status": "active", "vCPU 數量": "8 cores"},
        {"Status": "expired", "Email": "nope"},
        {"Status": ""},
        {"Status": "keep"},
    ],
)
def test_deletion_cancelled_on_an_unprocessed_row_needs_a_new_aged_preview(
    make_config, cancelled_with: dict[str, str]
) -> None:
    config = make_config(admin_email="admin@example.com")
    openstack = MagicMock()
    email = MagicMock()
    sheet = dict(SHEET_ROW)

    def run_pass(today: date, **cells: str) -> None:
        sheet.update(cells)
        repo = FakeRepo((parse_record(sheet, row_number=2),))
        run(config, repo, openstack, email, today=today)
        for update in repo.writes:
            sheet.update(serialize_row_update(update))

    run_pass(date(2026, 3, 25), Status="pending_delete")
    assert sheet["DeletePreviewSentAt"] == "2026-03-25"
    run_pass(date(2026, 3, 26), **cancelled_with)
    assert sheet["DeletePreviewSentAt"] == ""

    # Resumed straight at ready_to_delete, with the bad cells fixed.
    run_pass(date(2026, 9, 1), **{**SHEET_ROW, "Status": "ready_to_delete"})
    openstack.delete_user_and_project.assert_not_called()

    run_pass(date(2026, 9, 2), Status="pending_delete")
    assert email.send_delete_preview_email.call_count == 2
    run_pass(date(2026, 9, 5), Status="ready_to_delete")
    openstack.delete_user_and_project.assert_not_called()
    run_pass(date(2026, 9, 6), Status="ready_to_delete")
    openstack.delete_user_and_project.assert_called_once_with("test_user")


@pytest.mark.parametrize(
    ("cancelled_with", "status_after"),
    [("renewal", "active"), ("expired", "expired"), ("expiring", "expiring")],
)
def test_cancelled_deletion_needs_a_new_aged_preview(
    make_config, cancelled_with: str, status_after: str
) -> None:
    config = make_config(admin_email="admin@example.com")
    openstack = MagicMock()
    email = MagicMock()
    # The sheet round-trip matters: cancelling must blank the stored date.
    sheet = {
        "使用者名稱": "test_user",
        "Email": "test@example.com",
        "使用時間": "一個月",
        "Status": "pending_delete",
        "ExpiryDate": "2026-03-25",
        "ExpiryEmailSentAt": "2026-03-11",
    }

    def run_pass(today: date, status: str) -> None:
        sheet["Status"] = status
        repo = FakeRepo((parse_sheet_row(sheet, row_number=2),))
        outcome = run(config, repo, openstack, email, today=today)
        # expired has no processor, so clearing its date is not a processed row.
        expected = [] if status == "expired" else [True]
        assert [result.success for result in outcome.results] == expected
        for update in repo.writes:
            sheet.update(serialize_row_update(update))

    run_pass(date(2026, 3, 25), "pending_delete")
    assert sheet["DeletePreviewSentAt"] == "2026-03-25"
    run_pass(date(2026, 3, 26), cancelled_with)
    assert sheet["Status"] == status_after
    assert sheet["DeletePreviewSentAt"] == ""

    run_pass(date(2026, 9, 1), "pending_delete")
    assert email.send_delete_preview_email.call_count == 2
    assert sheet["DeletePreviewSentAt"] == "2026-09-01"

    run_pass(date(2026, 9, 4), "ready_to_delete")
    openstack.delete_user_and_project.assert_not_called()
    run_pass(date(2026, 9, 5), "ready_to_delete")
    openstack.delete_user_and_project.assert_called_once_with("test_user")
    assert sheet["Status"] == "deleted"


def test_run_refuses_rows_that_share_a_username(make_row, make_config) -> None:
    # Row 2 was purged but its sheet write failed. Acting on both rows would
    # create the new account from row 4 and delete it on the next retry of row 2.
    old = make_row(
        row_number=2,
        username="alice",
        status=Status.READY_TO_DELETE,
        delete_preview_sent_at=date(2026, 3, 1),
    )
    unparseable = InvalidRow(
        row_number=3,
        username="ALICE",
        status=Status.PENDING_DELETE,
        reason="bad date",
        has_delete_preview=True,
    )
    new = make_row(row_number=4, username="Alice", email="not-an-email", status=Status.APPROVED)
    other = make_row(row_number=5, username="bob", status=Status.APPROVED)
    openstack = MagicMock()
    openstack.account_exists.return_value = False
    repo = FakeRepo((old, unparseable, new, other))

    outcome = run(make_config(), repo, openstack, MagicMock(), today=date(2026, 3, 25))

    openstack.delete_user_and_project.assert_not_called()
    assert [c.args[0] for c in openstack.create_user_and_project.call_args_list] == [other]
    assert [(row.row_number, row.username, row.status, row.reason) for row in outcome.invalid] == [
        (2, "alice", Status.READY_TO_DELETE, "Username is also on row 3, 4"),
        (3, "ALICE", Status.PENDING_DELETE, "bad date; Username is also on row 2, 4"),
        (4, "Alice", Status.APPROVED, "Invalid email; Username is also on row 2, 3"),
    ]
    assert outcome.invalid[1].has_delete_preview
    assert [result.row for result in outcome.results] == [other]
    assert [update.row_number for update in repo.writes] == [5]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (Status.READY_TO_DELETE, Status.APPROVED),
        (Status.APPROVED, Status.READY_TO_DELETE),
        # An expired row is not processed, but its account still exists.
        (Status.EXPIRED, Status.READY_TO_DELETE),
        (Status.READY_TO_DELETE, Status.EXPIRED),
        (Status.EXPIRED, Status.RENEWAL),
    ],
)
def test_run_refuses_two_rows_with_the_same_username(
    make_row, make_config, first: Status, second: Status
) -> None:
    rows = tuple(
        make_row(
            row_number=number,
            username="alice",
            status=status,
            delete_preview_sent_at=(
                date(2026, 3, 1) if status is Status.READY_TO_DELETE else None
            ),
        )
        for number, status in ((2, first), (3, second))
    )
    openstack = MagicMock()
    openstack.account_exists.return_value = False
    repo = FakeRepo(rows)

    outcome = run(make_config(), repo, openstack, MagicMock(), today=date(2026, 3, 25))

    assert openstack.mock_calls == []
    assert repo.writes == []
    assert outcome.results == ()
    # The expired row blocks the other one without being reported itself.
    assert [(row.row_number, row.reason) for row in outcome.invalid] == [
        (row.row_number, f"Username is also on row {5 - row.row_number}")
        for row in rows
        if row.status is not Status.EXPIRED
    ]


def test_run_reports_rows_without_a_username_as_invalid_not_shared(
    make_row, make_config
) -> None:
    rows = tuple(make_row(row_number=number, username="") for number in (2, 3))

    outcome = run(make_config(), FakeRepo(rows), MagicMock(), MagicMock())

    assert [row.reason for row in outcome.invalid] == ["Invalid username"] * 2


@pytest.mark.parametrize("finished", [Status.DELETED, None])
def test_run_allows_a_username_reused_from_a_finished_row(
    make_row, make_config, finished: Status | None
) -> None:
    old = make_row(row_number=2, username="alice", status=finished)
    new = make_row(row_number=3, username="alice", status=Status.APPROVED)
    openstack = MagicMock()
    openstack.account_exists.return_value = False

    outcome = run(
        make_config(), FakeRepo((old, new)), openstack, MagicMock(), today=date(2026, 3, 25)
    )

    openstack.create_user_and_project.assert_called_once()
    assert outcome.invalid == ()
