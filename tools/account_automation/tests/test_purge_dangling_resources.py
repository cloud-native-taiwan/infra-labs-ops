from __future__ import annotations

import importlib.util
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from openstack.exceptions import ForbiddenException, NotFoundException

from account_automation.services.rgw_admin import RgwBucket


# A realistic Keystone project ID (32-char hex) and its implicit-tenant UID.
# Using a well-formed ID keeps the purge-path fixtures honest against the
# client-side project-id/UID shape guards.
_PID = "11111111111111111111111111111111"
_UID = f"{_PID}${_PID}"


def _load_script_module():
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "purge_dangling_resources.py"
    )
    spec = importlib.util.spec_from_file_location("purge_dangling_resources", script_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_passes_rgw_client_with_explicit_host_header(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    captured: dict[str, object] = {}

    def fake_collect_dangling(conn, valid_projects, rgw=None):
        captured["rgw"] = rgw
        return {}, []

    monkeypatch.setenv("RGW_ADMIN_SECRET", "secret-key")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "purge_dangling_resources.py",
            "--cloud",
            "openstack",
            "--rgw-admin-url",
            "https://s3.cloudnative.tw:6780",
            "--rgw-admin-access-key",
            "access-key",
            "--rgw-admin-region",
            "cloudnative",
        ],
    )
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: object())
    monkeypatch.setattr(module, "_get_valid_project_ids", lambda conn: frozenset())
    monkeypatch.setattr(module, "_collect_dangling", fake_collect_dangling)

    with pytest.raises(SystemExit) as excinfo:
        module.main()

    assert excinfo.value.code == 0
    rgw = captured["rgw"]
    assert rgw is not None
    assert rgw._session.headers["Host"] == "s3.cloudnative.tw:6780"


def test_main_errors_when_rgw_secret_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    monkeypatch.delenv("RGW_ADMIN_SECRET", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "purge_dangling_resources.py",
            "--rgw-admin-url",
            "https://s3.cloudnative.tw:6780",
            "--rgw-admin-access-key",
            "access-key",
        ],
    )
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: object())

    with pytest.raises(SystemExit) as excinfo:
        module.main()

    # argparse parser.error exits with code 2.
    assert excinfo.value.code == 2


def test_main_reads_rgw_secret_from_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    module = _load_script_module()
    secret_path = tmp_path / "rgw_secret"
    secret_path.write_text("file-secret\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_client(admin_url, access_key, secret_key, region):
        captured["secret_key"] = secret_key
        return object()

    monkeypatch.delenv("RGW_ADMIN_SECRET", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "purge_dangling_resources.py",
            "--rgw-admin-url",
            "https://s3.cloudnative.tw:6780",
            "--rgw-admin-access-key",
            "access-key",
            "--secret-file",
            str(secret_path),
        ],
    )
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: object())
    monkeypatch.setattr(module, "RgwAdminClient", fake_client)
    monkeypatch.setattr(module, "_get_valid_project_ids", lambda conn: frozenset())
    monkeypatch.setattr(module, "_collect_dangling", lambda conn, valid, rgw=None: ({}, []))

    with pytest.raises(SystemExit) as excinfo:
        module.main()

    assert excinfo.value.code == 0
    # The trailing newline in the secret file must be stripped before signing.
    assert captured["secret_key"] == "file-secret"


def test_main_skips_project_that_reappeared_before_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    purged: list[str] = []

    # Empty at scan time (orphan), but present on the pre-delete re-check.
    calls = iter([frozenset(), frozenset({_PID})])
    monkeypatch.setattr(module, "_get_valid_project_ids", lambda conn: next(calls))
    monkeypatch.setattr(module, "_collect_dangling", lambda conn, valid, rgw=None: ({_PID: {"volumes": [object()]}}, []))
    monkeypatch.setattr(module, "_purge_project", lambda *a, **k: purged.append(a[1]))
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: object())
    monkeypatch.setattr(sys, "argv", ["purge_dangling_resources.py", "--force"])

    with pytest.raises(SystemExit) as excinfo:
        module.main()

    assert excinfo.value.code == 0
    assert purged == []  # reappeared project must not be purged


def test_main_aborts_when_reverify_returns_no_projects(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script_module()
    purged: list[str] = []

    # Non-empty at scan, but empty on the re-check (transient/auth glitch):
    # an empty set would mark every project an orphan, so purge must abort.
    calls = iter([frozenset({"other"}), frozenset()])
    monkeypatch.setattr(module, "_get_valid_project_ids", lambda conn: next(calls))
    monkeypatch.setattr(module, "_collect_dangling", lambda conn, valid, rgw=None: ({_PID: {"volumes": [object()]}}, []))
    monkeypatch.setattr(module, "_purge_project", lambda *a, **k: purged.append(a[1]))
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: object())
    monkeypatch.setattr(sys, "argv", ["purge_dangling_resources.py", "--force"])

    with pytest.raises(SystemExit) as excinfo:
        module.main()

    assert excinfo.value.code == 1
    assert purged == []


def test_scan_rgw_tracks_orphaned_rgw_users_without_buckets() -> None:
    module = _load_script_module()
    result = defaultdict(lambda: defaultdict(list))
    rgw = SimpleNamespace(
        list_implicit_tenant_uids=lambda: [_UID],
        list_user_buckets=lambda project_id: [],
    )

    module._scan_rgw(rgw, frozenset(), result)

    assert result[_PID]["rgw_users"] == [_UID]
    assert result[_PID]["object_containers"] == []


def test_purge_project_deletes_rgw_buckets_then_rgw_users() -> None:
    module = _load_script_module()
    conn = SimpleNamespace()
    calls: list[tuple[str, str]] = []

    def delete_bucket(bucket_name: str, *, tenant: str = "") -> None:
        calls.append(("bucket", f"{bucket_name}:{tenant}"))

    def delete_user(uid: str) -> None:
        calls.append(("user", uid))

    rgw = SimpleNamespace(delete_bucket=delete_bucket, delete_user=delete_user)

    module._purge_project(
        conn,
        _PID,
        {
            "object_containers": [
                RgwBucket(name="bucket-a", tenant=_PID, num_objects=1, size_bytes=1),
            ],
            "rgw_users": [_UID],
        },
        dry_run=False,
        rgw=rgw,
    )

    assert calls == [
        ("bucket", f"bucket-a:{_PID}"),
        ("user", _UID),
    ]


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    conn: MagicMock,
    *argv: str,
    rgw: object = None,
    unlisted_projects: dict[str, object] | None = None,
) -> int:
    """Run the script against *conn*, whose project listing only returns ``live``.

    ``unlisted_projects`` maps a project id missing from that listing to what
    looking it up returns, or raises if it is an exception. Other ids are gone.
    """
    module = _load_script_module()
    conn.identity.projects.return_value = [SimpleNamespace(id="live")]

    def get_project(project_id: str) -> object:
        found = (unlisted_projects or {}).get(project_id, NotFoundException())
        if isinstance(found, Exception):
            raise found
        return found

    conn.identity.get_project.side_effect = get_project
    monkeypatch.setattr(module.openstack, "connect", lambda cloud: conn)
    if rgw is not None:
        monkeypatch.setenv("RGW_ADMIN_SECRET", "secret-key")
        monkeypatch.setattr(module, "RgwAdminClient", lambda *args: rgw)
        argv += ("--rgw-admin-url", "https://rgw.example.com", "--rgw-admin-access-key", "key")
    monkeypatch.setattr(sys, "argv", ["purge_dangling_resources.py", *argv])
    try:
        module.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


@pytest.mark.parametrize("argv", [["--force"], ["--dry-run"], ["--force", "--project-id", _PID]])
def test_failed_listing_reports_incomplete_scan(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock, caplog, argv: list[str],
) -> None:
    mock_conn.block_storage.volumes.side_effect = RuntimeError("api down")

    with caplog.at_level("INFO"):
        code = _run_main(monkeypatch, mock_conn, *argv)

    assert code == 1
    assert "Scan incomplete" in caplog.text
    assert "volumes" in caplog.text
    assert "No dangling resources found" not in caplog.text


def test_incomplete_scan_purges_what_it_found_and_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock,
) -> None:
    mock_conn.block_storage.volumes.side_effect = RuntimeError("api down")
    mock_conn.image.images.return_value = [SimpleNamespace(id="img1", name="img", owner=_PID)]

    assert _run_main(monkeypatch, mock_conn, "--force") == 1
    mock_conn.image.delete_image.assert_called_once_with("img1")


@pytest.mark.parametrize("failing", ["list_implicit_tenant_uids", "list_user_buckets"])
def test_failed_rgw_listing_reports_incomplete_scan(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock, caplog, failing: str,
) -> None:
    rgw = MagicMock()
    rgw.list_implicit_tenant_uids.return_value = [_UID]
    getattr(rgw, failing).side_effect = RuntimeError("rgw down")

    code = _run_main(monkeypatch, mock_conn, "--force", rgw=rgw)

    assert code == 1
    assert "Scan incomplete" in caplog.text
    rgw.delete_user.assert_not_called()


def test_clean_scan_and_clean_purge_exit_zero(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock,
) -> None:
    assert _run_main(monkeypatch, mock_conn, "--force") == 0

    mock_conn.image.images.return_value = [
        SimpleNamespace(id="orphan", name="orphan", owner=_PID),
        SimpleNamespace(id="owned", name="owned", owner="live"),
    ]
    assert _run_main(monkeypatch, mock_conn, "--force") == 0
    mock_conn.image.delete_image.assert_called_once_with("orphan")


@pytest.mark.parametrize(
    ("listing", "deletion"),
    [("volumes", "block_storage.delete_volume"), ("routers", "network.delete_router")],
)
def test_failed_deletion_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock, caplog, listing: str, deletion: str,
) -> None:
    service_name, method = deletion.split(".")
    service = getattr(mock_conn, service_name)
    getattr(service, listing).return_value = [
        SimpleNamespace(id="bad", name="bad", project_id=_PID),
        SimpleNamespace(id="good", name="good", project_id=_PID),
    ]
    getattr(service, method).side_effect = [RuntimeError("busy"), None]

    with caplog.at_level("INFO"):
        code = _run_main(monkeypatch, mock_conn, "--force")

    assert code == 1
    assert getattr(service, method).call_count == 2
    assert "Purge incomplete" in caplog.text


@pytest.mark.parametrize("failing", ["delete_bucket", "delete_user"])
def test_failed_rgw_deletion_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock, failing: str,
) -> None:
    rgw = MagicMock()
    rgw.list_implicit_tenant_uids.return_value = [_UID]
    rgw.list_user_buckets.return_value = [
        RgwBucket(name="data", tenant=_PID, num_objects=1, size_bytes=1),
    ]
    getattr(rgw, failing).side_effect = RuntimeError("rgw down")

    assert _run_main(monkeypatch, mock_conn, "--force", rgw=rgw) == 1


@pytest.mark.parametrize("mode", ["--force", "--dry-run"])
@pytest.mark.parametrize(
    "lookup",
    [SimpleNamespace(id=_PID), ForbiddenException("denied"), ConnectionError("reset")],
    ids=["live", "forbidden", "transport"],
)
def test_project_not_confirmed_gone_is_skipped_and_reported(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock, caplog, lookup: object, mode: str,
) -> None:
    # Both bulk listings omit _PID, as a Keystone list limit would.
    gone = "22222222222222222222222222222222"
    mock_conn.image.images.return_value = [
        SimpleNamespace(id="kept", name="kept", owner=_PID),
        SimpleNamespace(id="orphan", name="orphan", owner=gone),
    ]
    rgw = MagicMock()
    rgw.list_implicit_tenant_uids.return_value = [_UID]
    rgw.list_user_buckets.return_value = [
        RgwBucket(name="data", tenant=_PID, num_objects=1, size_bytes=1),
    ]

    with caplog.at_level("INFO"):
        code = _run_main(
            monkeypatch, mock_conn, mode, rgw=rgw, unlisted_projects={_PID: lookup}
        )

    assert code == 1
    deleted = [args.args[0] for args in mock_conn.image.delete_image.call_args_list]
    assert deleted == ([] if mode == "--dry-run" else ["orphan"])
    rgw.delete_bucket.assert_not_called()
    rgw.delete_user.assert_not_called()
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any(_PID in message for message in errors)
    assert "Would delete image kept" not in caplog.text
    assert ("Would delete image orphan" in caplog.text) is (mode == "--dry-run")


def test_each_project_is_looked_up_right_before_its_purge(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock,
) -> None:
    other = "22222222222222222222222222222222"
    mock_conn.image.images.return_value = [
        SimpleNamespace(id="img1", name="img1", owner=_PID),
        SimpleNamespace(id="img2", name="img2", owner=other),
    ]

    assert _run_main(monkeypatch, mock_conn, "--force") == 0

    relevant = [c for c in mock_conn.mock_calls if "get_project" in c[0] or "delete" in c[0]]
    assert relevant == [
        call.identity.get_project(_PID),
        call.image.delete_image("img1"),
        call.identity.get_project(other),
        call.image.delete_image("img2"),
    ]


def test_purge_waits_for_snapshots_before_volumes(
    monkeypatch: pytest.MonkeyPatch, mock_conn: MagicMock,
) -> None:
    snap = SimpleNamespace(id="snap1", name="snap", project_id=_PID)
    vol = SimpleNamespace(id="v1", name="vol", project_id=_PID)
    mock_conn.block_storage.snapshots.return_value = [snap]
    mock_conn.block_storage.volumes.return_value = [vol]

    assert _run_main(monkeypatch, mock_conn, "--force") == 0

    calls = mock_conn.block_storage.mock_calls
    assert (
        calls.index(call.delete_snapshot("snap1", force=True))
        < calls.index(call.wait_for_delete(snap))
        < calls.index(call.delete_volume("v1", force=True))
        < calls.index(call.wait_for_delete(vol))
    )
