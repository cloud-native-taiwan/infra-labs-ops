from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import replace
from datetime import date

from account_automation.config import AppConfig
from account_automation.logging_config import describe_exception
from account_automation.models import (
    InvalidRow,
    ProcessingResult,
    RowUpdate,
    RunOutcome,
    SheetRow,
    Status,
)
from account_automation.processors import registry
from account_automation.repositories.base import SheetRepository
from account_automation.sanitize import sanitize_exception_message
from account_automation.services.email_service import EmailService
from account_automation.services.openstack_service import OpenStackService
from account_automation import validators


LOGGER = logging.getLogger(__name__)

# DeletePreviewSentAt only means something in these statuses. Left on any other
# row, it would let a later deletion skip the preview and pass the age gate.
DELETION_STATUSES = frozenset(
    {Status.PENDING_DELETE, Status.READY_TO_DELETE, Status.DELETED}
)


def run(
    config: AppConfig,
    repo: SheetRepository,
    openstack: OpenStackService,
    email: EmailService,
    today: date | None = None,
) -> RunOutcome:
    current_day = today or date.today()
    rows = repo.read_all_rows()
    results: list[ProcessingResult] = []
    invalid: list[InvalidRow] = []

    # Every status but deleted means the account exists or is about to. That
    # includes expired, which has no processor: the account is only disabled.
    rows_by_username = _rows_by_username(
        row for row in rows if row.status not in (None, Status.DELETED)
    )

    for row in rows:
        clear_failure = (
            _clear_preview_only(row, repo, config) if _has_stale_preview(row) else None
        )
        if clear_failure is not None:
            results.append(clear_failure)

        # Status gating comes before validation: bad data only matters on a row
        # the tool would act on. Finished rows (DELETED, EXPIRED) and rows without
        # a status have no processor, so junk in them is not reported.
        processor = registry.get_processor(row.status) if row.status is not None else None
        if processor is None:
            LOGGER.debug(
                "Skipping row without processor row_number=%s username=%s status=%s",
                row.row_number,
                row.username,
                row.status,
            )
            continue

        others = [
            n for n in rows_by_username.get(row.username.lower(), []) if n != row.row_number
        ]
        shared = [f"Username is also on row {', '.join(map(str, others))}"] if others else []

        # Every reason is reported at once, so one sheet edit can fix them all.
        if isinstance(row, InvalidRow):
            reason = "; ".join([row.reason, *shared])
            invalid.append(_skip_invalid(replace(row, reason=reason)))
            continue
        is_valid, message = validators.validate_row(row)
        reasons = shared if is_valid else [message, *shared]
        if reasons:
            reason = "; ".join(reasons)
            invalid.append(
                _skip_invalid(InvalidRow(row.row_number, row.username, row.status, reason))
            )
            continue

        if clear_failure is not None:
            # Not processed this pass; the next run retries the clear first.
            continue

        try:
            result = processor(row, current_day, config, openstack, email)
        except Exception as exc:
            LOGGER.error(
                "Row failed row_number=%s username=%s status=%s error=%s",
                row.row_number,
                row.username,
                row.status,
                describe_exception(exc),
            )
            result = ProcessingResult.failure(row, str(exc))
        else:
            if not result.success:
                LOGGER.error(
                    "Row failed row_number=%s username=%s status=%s error=%s",
                    row.row_number,
                    row.username,
                    row.status,
                    sanitize_exception_message(result.message),
                )

        if result.success and result.update is not None and not config.dry_run:
            result = _write_update(row, repo, result.update) or result

        results.append(result)
        _log_result(row, result, action=_determine_action(result, config))

    return RunOutcome(results=tuple(results), invalid=tuple(invalid))


def _rows_by_username(rows: Iterable[SheetRow | InvalidRow]) -> dict[str, list[int]]:
    """Row numbers of ``rows`` per username.

    Each row acts on the account named by its username, so two rows for one
    name would act on each other's account: a deletion being retried would
    remove the account a newer row has just been given.
    """
    by_username: dict[str, list[int]] = {}
    for row in rows:
        # Keystone compares names without case. An empty name fails validation.
        # lower(), not casefold(): valid names are ASCII, and "ß" is not "ss".
        if row.username:
            by_username.setdefault(row.username.lower(), []).append(row.row_number)
    return by_username


def _has_stale_preview(row: SheetRow | InvalidRow) -> bool:
    if row.status in DELETION_STATUSES:
        return False
    if isinstance(row, InvalidRow):
        return row.has_delete_preview
    return row.delete_preview_sent_at is not None


def _write_update(
    row: SheetRow | InvalidRow, repo: SheetRepository, update: RowUpdate
) -> ProcessingResult | None:
    """Write one update; return a failure instead of raising if that fails."""
    try:
        repo.write_row_update(update)
    except Exception as exc:
        # Isolate the write so one bad row does not abort the pass.
        # The processor's OpenStack mutation already happened, but
        # those ops are idempotent, so recording a failure here lets
        # the next pass retry the write without corrupting state.
        # Exception: an approved row then needs an admin (see approved.py).
        LOGGER.error(
            "Failed to write sheet update for row_number=%s username=%s error=%s",
            row.row_number,
            row.username,
            describe_exception(exc),
        )
        return ProcessingResult.failure(row, f"Sheet write failed: {exc}")
    return None


def _clear_preview_only(
    row: SheetRow | InvalidRow, repo: SheetRepository, config: AppConfig
) -> ProcessingResult | None:
    """Blank a row's stale preview date; return a failure if the write fails."""
    # WARNING: a mistyped deletion status lands here and costs a new preview.
    LOGGER.warning(
        "Clearing stale DeletePreviewSentAt row_number=%s username=%s status=%s dry_run=%s",
        row.row_number,
        row.username,
        row.status,
        config.dry_run,
    )
    if config.dry_run:
        return None
    update = RowUpdate(row_number=row.row_number, clear_delete_preview_sent_at=True)
    return _write_update(row, repo, update)


def _skip_invalid(row: InvalidRow) -> InvalidRow:
    LOGGER.warning(
        "Skipping invalid row row_number=%s username=%s status=%s reason=%s",
        row.row_number,
        row.username,
        row.status,
        row.reason,
    )
    return row


def _determine_action(result: ProcessingResult, config: AppConfig) -> str:
    if not result.success:
        return "failed"
    if result.update is None:
        return "none"
    if config.dry_run:
        return "dry-run"
    return "sheet-update"


def _log_result(row: SheetRow, result: ProcessingResult, action: str) -> None:
    LOGGER.info(
        "Processed row row_number=%s username=%s status=%s action=%s success=%s",
        row.row_number,
        row.username,
        row.status,
        action,
        result.success,
    )
