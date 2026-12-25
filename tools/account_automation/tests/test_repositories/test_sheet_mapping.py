from datetime import date

import pytest

from account_automation.models import InvalidRow, RowUpdate, Status
from account_automation.repositories._sheet_mapping import (
    parse_record,
    parse_sheet_row,
    serialize_row_update,
)


def test_parse_sheet_row_handles_blank_optional_values() -> None:
    row = parse_sheet_row(
        {
            "時間戳記": "2026/3/25 下午 1:00:05",
            "姓名": "John Doe",
            "使用者名稱": "johndoe",
            "Email": "johndoe@gmail.com",
            "使用用途": "test",
            "使用時間": "一個月",
            "vCPU 數量": "1",
            "記憶體 (GB)": "1",
            "儲存空間 (GB)": "1",
            "其餘設備": None,
            "Status": "",
            "ExpiryDate": "",
            "ExpiryEmailSentAt": "",
        },
        row_number=2,
    )

    assert row.quota.extras == frozenset()
    assert row.status is None
    assert row.expiry_date is None
    assert row.expiry_email_sent_at is None


def test_parse_sheet_row_blank_quota_fields_become_none() -> None:
    row = parse_sheet_row(
        {
            "時間戳記": "2026/3/25 下午 1:00:05",
            "姓名": "Jane Doe",
            "使用者名稱": "janedoe",
            "Email": "janedoe@gmail.com",
            "使用用途": "test",
            "使用時間": "一個月",
            "vCPU 數量": "",
            "記憶體 (GB)": None,
            "儲存空間 (GB)": "  ",
            "其餘設備": "",
            "Status": "",
            "ExpiryDate": "",
            "ExpiryEmailSentAt": "",
        },
        row_number=3,
    )

    assert row.quota.vcpus is None
    assert row.quota.ram_gb is None
    assert row.quota.storage_gb is None


def test_parse_sheet_row_unknown_status_warns_with_row_number(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        row = parse_sheet_row({"使用者名稱": "dave", "Status": "approvd"}, row_number=5)

    assert row.status is None
    assert "Unknown status 'approvd' row_number=5" in caplog.text


@pytest.mark.parametrize("bad_cell", [("ExpiryDate", "soon"), ("vCPU 數量", "lots")])
def test_parse_record_warns_once_for_unknown_status_on_unparseable_row(
    caplog: pytest.LogCaptureFixture, bad_cell: tuple[str, str]
) -> None:
    # Whether the bad cell is parsed before or after Status, the row's unknown
    # status is reported exactly once.
    record = {"使用者名稱": "erin", "Status": "rejected", bad_cell[0]: bad_cell[1]}

    with caplog.at_level("WARNING"):
        row = parse_record(record, row_number=6)

    assert isinstance(row, InvalidRow)
    assert row.status is None
    assert caplog.text.count("Unknown status 'rejected' row_number=6") == 1


@pytest.mark.parametrize(
    ("cell", "expected"),
    [("2026-03-01", True), ("last week", True), ("", False), ("  ", False), (None, False)],
)
def test_parse_record_tells_whether_an_invalid_row_has_a_preview_date(
    cell: str | None, expected: bool
) -> None:
    row = parse_record({"vCPU 數量": "lots", "DeletePreviewSentAt": cell}, row_number=6)

    assert isinstance(row, InvalidRow)
    assert row.has_delete_preview is expected


def test_parse_sheet_row_non_numeric_quota_value_raises() -> None:
    with pytest.raises(ValueError, match="Non-numeric value '8 cores' in column vCPU 數量"):
        parse_sheet_row(
            {
                "時間戳記": "2026/3/25 下午 1:00:05",
                "姓名": "Jane Doe",
                "使用者名稱": "janedoe",
                "Email": "janedoe@gmail.com",
                "使用用途": "test",
                "使用時間": "一個月",
                "vCPU 數量": "8 cores",
                "記憶體 (GB)": "16",
                "儲存空間 (GB)": "100",
                "其餘設備": "",
                "Status": "",
                "ExpiryDate": "",
                "ExpiryEmailSentAt": "",
            },
            row_number=4,
        )


def test_serialize_row_update_omits_none_fields() -> None:
    assert serialize_row_update(RowUpdate(row_number=2)) == {}


def test_serialize_row_update_clears_expiry_email_sent_at() -> None:
    update = RowUpdate(row_number=2, clear_expiry_email_sent_at=True)
    assert serialize_row_update(update) == {"ExpiryEmailSentAt": ""}


def test_serialize_row_update_clear_with_other_fields() -> None:
    update = RowUpdate(
        row_number=2,
        status=Status.ACTIVE,
        expiry_date=date(2026, 9, 1),
        clear_expiry_email_sent_at=True,
    )
    assert serialize_row_update(update) == {
        "Status": "active",
        "ExpiryDate": "2026-09-01",
        "ExpiryEmailSentAt": "",
    }


def test_serialize_row_update_clear_takes_precedence_over_date() -> None:
    update = RowUpdate(
        row_number=2,
        expiry_email_sent_at=date(2026, 4, 10),
        clear_expiry_email_sent_at=True,
    )
    assert serialize_row_update(update) == {"ExpiryEmailSentAt": ""}


def test_serialize_row_update_clears_delete_preview_sent_at() -> None:
    update = RowUpdate(
        row_number=2,
        delete_preview_sent_at=date(2026, 3, 25),
        clear_delete_preview_sent_at=True,
    )
    assert serialize_row_update(update) == {"DeletePreviewSentAt": ""}


def test_serialize_row_update_with_delete_preview_sent_at() -> None:
    update = RowUpdate(row_number=2, delete_preview_sent_at=date(2026, 3, 25))
    result = serialize_row_update(update)
    assert result == {"DeletePreviewSentAt": "2026-03-25"}


def test_parse_sheet_row_with_delete_preview_sent_at() -> None:
    row = parse_sheet_row(
        {
            "時間戳記": "2026/3/25 下午 1:00:05",
            "姓名": "John Doe",
            "使用者名稱": "johndoe",
            "Email": "johndoe@gmail.com",
            "使用用途": "test",
            "使用時間": "一個月",
            "vCPU 數量": "1",
            "記憶體 (GB)": "1",
            "儲存空間 (GB)": "1",
            "其餘設備": "",
            "Status": "pending_delete",
            "ExpiryDate": "2026-04-25",
            "ExpiryEmailSentAt": "",
            "DeletePreviewSentAt": "2026-03-24",
        },
        row_number=2,
    )
    assert row.delete_preview_sent_at == date(2026, 3, 24)


@pytest.mark.parametrize("cell", ["1,5", "4,8", "2,00", ",200", "1,2345"])
def test_parse_sheet_row_rejects_a_comma_that_is_not_a_thousands_separator(cell: str) -> None:
    with pytest.raises(ValueError, match="Non-numeric value"):
        parse_sheet_row({"vCPU 數量": cell}, row_number=2)


@pytest.mark.parametrize(("cell", "expected"), [("2,000", 2000), ("1,234,567", 1234567)])
def test_parse_sheet_row_accepts_thousands_separators(cell: str, expected: int) -> None:
    assert parse_sheet_row({"vCPU 數量": cell}, row_number=2).quota.vcpus == expected
