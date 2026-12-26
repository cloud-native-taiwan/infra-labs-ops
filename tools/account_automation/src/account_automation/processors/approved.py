import secrets
from datetime import date

from account_automation.config import AppConfig
from account_automation.duration import parse_duration
from account_automation.models import ProcessingResult, RowUpdate, SheetRow, Status
from account_automation.sanitize import sanitize_exception_message
from account_automation.services.email_service import EmailService
from account_automation.services.openstack_service import OpenStackService


def process(
    row: SheetRow,
    today: date,
    config: AppConfig,
    openstack: OpenStackService,
    email: EmailService,
) -> ProcessingResult:
    if row.status != Status.APPROVED:
        return ProcessingResult.skip(row)

    try:
        expiry_date = row.expiry_date or today + parse_duration(row.duration_raw)
        # Left untouched: nobody holds its password, a duplicate username must not
        # re-quota someone else's account, and a project alone may be a previous
        # tenant's data. create_user_and_project would reuse it (for its retries).
        if openstack.account_exists(row.username):
            return ProcessingResult.failure(
                row, _existing_account_message(row.username, expiry_date)
            )

        password = secrets.token_urlsafe(16)
        openstack.create_user_and_project(row, password)
        email.send_welcome_email(row, password, expiry_date)
    except Exception as exc:
        return ProcessingResult.failure(row, sanitize_exception_message(str(exc)))

    return ProcessingResult(
        row=row,
        update=RowUpdate(
            row_number=row.row_number,
            status=Status.ACTIVE,
            expiry_date=expiry_date,
        ),
        success=True,
        message="",
    )


def _existing_account_message(username: str, expiry_date: date) -> str:
    return (
        f"A user or project named {username} already exists, so it was left untouched "
        "and the row stays approved. First check whose it is, and whether another row "
        "has this username. If it is left over from an incomplete deletion, finish "
        "that deletion: the old row must reach Status deleted before this row can be "
        "provisioned, or the old row's next retry deletes this person's account. "
        "Otherwise an earlier run probably stopped before the welcome e-mail or the "
        "sheet update. If it belongs to this row's person and nobody uses it yet, "
        f"run: account-automation delete {username} "
        "and the next run creates it again and sends the e-mail. If it is in use, "
        "check its role and quota, set a password if needed with: openstack user set "
        f"--password-prompt --domain <domain-id> {username} and then set Status to "
        f"active and ExpiryDate to {expiry_date.isoformat()} in the sheet."
    )
