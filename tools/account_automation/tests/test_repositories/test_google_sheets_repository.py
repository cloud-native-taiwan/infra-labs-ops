import json
from datetime import date
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import gspread
import pytest

from account_automation.models import InvalidRow, ResourceQuota, RowUpdate, SheetRow, Status
from account_automation.repositories.google_sheets import (
    GOOGLE_API_TIMEOUT_SECONDS,
    GoogleSheetsRepository,
)


def test_google_sheets_repository_reads_rows(make_config, mock_gspread) -> None:
    service_account, worksheet = mock_gspread
    worksheet.get_all_records.return_value = [
        {
            "時間戳記": "2026/3/25 下午 1:00:05",
            "使用者條款": "我同意",
            "姓名": "John Doe",
            "使用者名稱": "johndoe",
            "Email": "johndoe@gmail.com",
            "使用用途": "test",
            "使用時間": "一個月",
            "使用條件": "貢獻程式碼、文件內容等至開源軟體",
            "使用條件補充說明": "test",
            "vCPU 數量": 1,
            "記憶體 (GB)": 1,
            "儲存空間 (GB)": 1,
            "其餘設備": "Load Balancer, GPU",
            "如何得知 CNTUG Infra Labs 資訊？": "friend",
            "Status": "approved",
            "ExpiryDate": "2026-04-25",
            "ExpiryEmailSentAt": "",
            "DeletePreviewSentAt": "",
        }
    ]

    repository = GoogleSheetsRepository(make_config())

    rows = repository.read_all_rows()

    service_account.assert_called_once_with(json.loads(make_config().google_service_account_json))
    assert len(rows) == 1
    assert rows[0].row_number == 2
    assert rows[0].timestamp == "2026/3/25 下午 1:00:05"
    assert rows[0].name == "John Doe"
    assert rows[0].username == "johndoe"
    assert rows[0].email == "johndoe@gmail.com"
    assert rows[0].purpose == "test"
    assert rows[0].duration_raw == "一個月"
    assert rows[0].status is Status.APPROVED
    assert rows[0].expiry_date == date(2026, 4, 25)
    assert rows[0].expiry_email_sent_at is None
    assert rows[0].quota.vcpus == 1
    assert rows[0].quota.ram_gb == 1
    assert rows[0].quota.storage_gb == 1
    assert rows[0].quota.extras == frozenset({"Load Balancer", "GPU"})


@pytest.fixture
def mock_gspread(mocker):
    worksheet = Mock()
    worksheet.row_values.return_value = [
        "時間戳記",
        "Status",
        "ExpiryDate",
        "ExpiryEmailSentAt",
        "DeletePreviewSentAt",
    ]
    client = Mock()
    client.open_by_key.return_value.worksheet.return_value = worksheet
    patch = mocker.patch(
        "account_automation.repositories.google_sheets.gspread.service_account_from_dict",
        return_value=client,
    )
    return patch, worksheet


def test_google_sheets_repository_reads_service_account_from_file_path(
    tmp_path: Path, make_config, mock_gspread
) -> None:
    service_account_patch, _ = mock_gspread
    service_account_path = tmp_path / "service-account.json"
    service_account_path.write_text('{"type":"service_account"}', encoding="utf-8")

    GoogleSheetsRepository(
        make_config(google_service_account_json=str(service_account_path))
    )

    service_account_patch.assert_called_once_with({"type": "service_account"})


def test_google_sheets_repository_preserves_file_read_errors_for_service_account_path(
    make_config, mock_gspread, mocker
) -> None:
    mocker.patch(
        "account_automation.repositories.google_sheets.Path.read_text",
        side_effect=PermissionError("Permission denied"),
    )

    with pytest.raises(PermissionError, match="Permission denied"):
        GoogleSheetsRepository(
            make_config(google_service_account_json="/some/path.json")
        )


def test_google_sheets_repository_writes_updates_using_detected_columns(
    make_config, mock_gspread
) -> None:
    _, worksheet = mock_gspread
    worksheet.row_values.return_value = [
        "時間戳記",
        "Status",
        "姓名",
        "ExpiryEmailSentAt",
        "ExpiryDate",
        "DeletePreviewSentAt",
    ]

    repository = GoogleSheetsRepository(make_config())
    repository.write_row_update(
        RowUpdate(
            row_number=4,
            status=Status.ACTIVE,
            expiry_date=date(2026, 4, 25),
            expiry_email_sent_at=date(2026, 4, 10),
        )
    )

    worksheet.batch_update.assert_called_once_with([
        {"range": "B4", "values": [["active"]]},
        {"range": "E4", "values": [["2026-04-25"]]},
        {"range": "D4", "values": [["2026-04-10"]]},
    ])


def test_google_sheets_repository_clears_expiry_email_sent_at(
    make_config, mock_gspread
) -> None:
    _, worksheet = mock_gspread
    worksheet.row_values.return_value = [
        "時間戳記",
        "Status",
        "ExpiryDate",
        "ExpiryEmailSentAt",
        "DeletePreviewSentAt",
    ]

    repository = GoogleSheetsRepository(make_config())
    repository.write_row_update(
        RowUpdate(
            row_number=4,
            status=Status.ACTIVE,
            clear_expiry_email_sent_at=True,
        )
    )

    worksheet.batch_update.assert_called_once_with([
        {"range": "B4", "values": [["active"]]},
        {"range": "D4", "values": [[""]]},
    ])


@pytest.mark.parametrize(
    "missing", ["Status", "ExpiryDate", "ExpiryEmailSentAt", "DeletePreviewSentAt"]
)
def test_google_sheets_repository_raises_for_missing_required_column(
    make_config, mock_gspread, missing: str
) -> None:
    _, worksheet = mock_gspread
    worksheet.row_values.return_value = [
        header for header in worksheet.row_values.return_value if header != missing
    ]

    with pytest.raises(ValueError, match=f"Missing required column: {missing}"):
        GoogleSheetsRepository(make_config())


def test_google_sheets_repository_reads_cells_as_text(make_config, mock_gspread) -> None:
    _, worksheet = mock_gspread
    # Run gspread's real get_all_records so its number conversion is in play.
    worksheet.get_all_records = partial(gspread.Worksheet.get_all_records, worksheet)
    worksheet.get.return_value = [
        ["使用者名稱", "vCPU 數量", "記憶體 (GB)", "儲存空間 (GB)", "Status"],
        ["0123456", "2", "", "2,000", "active"],
        ["007", "2", "4", "40", "active"],
        ["7", "2", "4", "40", "active"],
        ["1e5", "2.5", "4", "40", "active"],
    ]

    rows = GoogleSheetsRepository(make_config()).read_all_rows()

    assert [row.username for row in rows] == ["0123456", "007", "7", "1e5"]
    assert isinstance(rows[0], SheetRow)
    assert rows[0].quota == ResourceQuota(vcpus=2, ram_gb=None, storage_gb=2000)
    assert isinstance(rows[3], InvalidRow)
    assert "Non-numeric value '2.5' in column vCPU" in rows[3].reason


def test_google_sheets_repository_returns_unparseable_row_as_invalid(
    make_config, mock_gspread
) -> None:
    _, worksheet = mock_gspread
    worksheet.get_all_records.return_value = [
        {"使用者名稱": "carol", "Status": "active", "ExpiryDate": "next week"},
        {"使用者名稱": "dave", "Status": "active", "ExpiryDate": "2026-04-25"},
    ]

    rows = GoogleSheetsRepository(make_config()).read_all_rows()

    assert rows[0] == InvalidRow(
        row_number=2,
        username="carol",
        status=Status.ACTIVE,
        reason="ValueError: Invalid isoformat string: 'next week'",
    )
    # A bad row must not drop or renumber the good row after it.
    assert len(rows) == 2
    assert isinstance(rows[1], SheetRow)
    assert (rows[1].row_number, rows[1].username) == (3, "dave")


def test_google_sheets_repository_sets_timeout_before_network_calls(
    make_config, mock_gspread
) -> None:
    service_account_patch, _ = mock_gspread
    client = service_account_patch.return_value

    GoogleSheetsRepository(make_config())

    client.set_timeout.assert_called_once_with(GOOGLE_API_TIMEOUT_SECONDS)
    call_names = [name for name, _, _ in client.mock_calls]
    assert call_names.index("set_timeout") < call_names.index("open_by_key")
