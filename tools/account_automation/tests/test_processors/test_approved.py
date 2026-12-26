from datetime import date
from unittest.mock import MagicMock

from account_automation.models import ProcessingResult, RowUpdate, Status
from account_automation.processors import approved
from account_automation.sanitize import sanitize_exception_message


def test_process_approved_happy_path(make_row, make_config, mocker) -> None:
    row = make_row(status=Status.APPROVED, expiry_date=None)
    config = make_config()
    today = date(2026, 3, 25)
    openstack = MagicMock()
    email = MagicMock()
    openstack.account_exists.return_value = False
    token_mock = mocker.patch(
        "account_automation.processors.approved.secrets.token_urlsafe",
        return_value="generated-password",
    )

    result = approved.process(row, today, config, openstack, email)

    assert result == ProcessingResult(
        row=row,
        update=RowUpdate(
            row_number=row.row_number,
            status=Status.ACTIVE,
            expiry_date=date(2026, 4, 25),
        ),
        success=True,
        message="",
    )
    openstack.account_exists.assert_called_once_with(row.username)
    token_mock.assert_called_once_with(16)
    openstack.create_user_and_project.assert_called_once_with(row, "generated-password")
    email.send_welcome_email.assert_called_once_with(row, "generated-password", date(2026, 4, 25))


def test_process_approved_keeps_stored_expiry_date(make_row, make_config) -> None:
    # Not the 2026-04-25 that one month from today would give.
    stored = date(2026, 12, 31)
    row = make_row(status=Status.APPROVED, expiry_date=stored)
    openstack = MagicMock()
    email = MagicMock()
    openstack.account_exists.return_value = False

    result = approved.process(row, date(2026, 3, 25), make_config(), openstack, email)

    assert result.update is not None
    assert result.update.expiry_date == stored
    assert email.send_welcome_email.call_args.args[2] == stored


def test_process_approved_leaves_an_existing_account_untouched(make_row, make_config) -> None:
    # Nobody has the user's password, the row may be a duplicate username, or
    # the project may hold a previous tenant's leftovers.
    row = make_row(status=Status.APPROVED, expiry_date=None)
    openstack = MagicMock()
    email = MagicMock()
    openstack.account_exists.return_value = True

    result = approved.process(row, date(2026, 3, 26), make_config(), openstack, email)

    assert result.success is False
    assert result.update is None
    openstack.create_user_and_project.assert_not_called()
    email.send_welcome_email.assert_not_called()
    # The operator's instructions must survive the log sanitizer.
    assert sanitize_exception_message(result.message) == result.message
    assert f"openstack user set --password-prompt --domain <domain-id> {row.username}" in (
        result.message
    )
    assert f"account-automation delete {row.username}" in result.message
    assert "Status to active" in result.message
    assert "ExpiryDate to 2026-04-26" in result.message
    assert "incomplete deletion" in result.message
    assert "Status deleted" in result.message


def test_process_approved_returns_failure_when_openstack_create_fails(
    make_row, make_config, mocker
) -> None:
    row = make_row(status=Status.APPROVED)
    config = make_config()
    today = date(2026, 3, 25)
    openstack = MagicMock()
    email = MagicMock()
    openstack.account_exists.return_value = False
    openstack.create_user_and_project.side_effect = RuntimeError("openstack unavailable")
    mocker.patch(
        "account_automation.processors.approved.secrets.token_urlsafe",
        return_value="generated-password",
    )

    result = approved.process(row, today, config, openstack, email)

    assert result == ProcessingResult(
        row=row,
        update=None,
        success=False,
        message="openstack unavailable",
    )
    email.send_welcome_email.assert_not_called()


def test_process_approved_returns_failure_when_email_send_fails(
    make_row, make_config, mocker
) -> None:
    row = make_row(status=Status.APPROVED)
    config = make_config()
    today = date(2026, 3, 25)
    openstack = MagicMock()
    email = MagicMock()
    openstack.account_exists.return_value = False
    email.send_welcome_email.side_effect = RuntimeError("email unavailable")
    mocker.patch(
        "account_automation.processors.approved.secrets.token_urlsafe",
        return_value="generated-password",
    )

    result = approved.process(row, today, config, openstack, email)

    assert result == ProcessingResult(
        row=row,
        update=None,
        success=False,
        message="email unavailable",
    )
    openstack.create_user_and_project.assert_called_once_with(row, "generated-password")
