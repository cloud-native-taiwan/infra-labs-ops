"""scripts/setup_pyscript.sh, run for real with stub openstack and curl CLIs.

CloudKitty rates a period only with scripts whose start is at or before it, so
an upload without a past start rates every earlier period at $0 when that
period is reprocessed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_pyscript.sh"

OPENSTACK_STUB = """#!/bin/sh
echo "openstack $*" >> "$STUB_DIR/calls"
case "$*" in
  "token issue"*) echo test-token ;;
  "endpoint list"*) echo http://rating.test ;;
  "rating pyscript delete"*)
    [ "$STUB_FAIL" = delete-ignored ] || echo '[]' > "$STUB_DIR/stored"
    [ "$STUB_FAIL" != delete ] || exit 1 ;;
  "rating pyscript create"*)
    cp "$5" "$STUB_DIR/restored"
    # The real CLI prints the source in its Data column.
    cat "$5"
    [ "$STUB_FAIL" != restore ] || { cat "$5" >&2; exit 1; } ;;
  *" list"*) echo '[]' ;;
esac
"""

# The rejected create echoes the token to prove response bodies are not logged.
CURL_STUB = """#!/bin/sh
echo "curl $*" >> "$STUB_DIR/calls"
case "$*" in
  *force=true*) call=create ;;
  */scripts/old-id) call=fetch ;;
  *) call=list ;;
esac
status=
prev=
for arg; do
  case "$prev $arg" in
    "-H @"*) cat "${arg#@}" >> "$STUB_DIR/headers-$call" ;;
    "-w "*http_code*) status=yes ;;
  esac
  prev=$arg
done
finish() {
  [ -z "$status" ] || printf '\\n%s' "$1"
  exit "$2"
}
if [ "$call" = create ]; then
  cat > "$STUB_DIR/body"
  new='{"name": "infra-labs-rate", "script_id": "new-id", "start": "2014-01-01T00:00:00"}'
  case "$STUB_FAIL" in
    create | delete-ignored | restore) echo 'rejected by api: test-token'; finish 400 22 ;;
    create-and-relist) finish 000 28 ;;
    create-response-lost) echo "[$new]" > "$STUB_DIR/stored"; finish 000 28 ;;
    create-empty-id) echo '{"script_id": ""}'; finish 200 0 ;;
    create-wrong-start)
      echo '[{"name": "infra-labs-rate", "script_id": "new-id", "start": "2026-01-01T00:00:00"}]' \\
        > "$STUB_DIR/stored"
      finish 000 28 ;;
  esac
  echo "[$new]" > "$STUB_DIR/stored"
  echo "$new"
  finish 201 0
fi
if [ "$call" = fetch ]; then
  case "$STUB_FAIL" in
    fetch-empty) echo '{"script_id": "old-id", "data": ""}'; exit 0 ;;
    fetch-no-data) echo '{"script_id": "old-id"}'; exit 0 ;;
  esac
  cat "$STUB_DIR/old.json"
  [ "$STUB_FAIL" != fetch ] || exit 22
  exit 0
fi
[ "$STUB_FAIL" = list ] && exit 7
[ "$STUB_FAIL" = create-and-relist ] && [ -e "$STUB_DIR/body" ] && exit 7
echo "{\\"scripts\\": $(cat "$STUB_DIR/stored")}"
"""

OLD_SCRIPT = {
    "name": "infra-labs-rate",
    "script_id": "old-id",
    "start": "2014-01-01T00:00:00",
}
OLD_SOURCE = 'RATE = "old-source \\n"  # old-source\n\n'


def _run(
    tmp_path: Path,
    fail: str = "",
    stored: bool = True,
    script: Path = SCRIPT,
    bash_args: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    for name, text in (("openstack", OPENSTACK_STUB), ("curl", CURL_STUB)):
        stub = tmp_path / name
        stub.write_text(text)
        stub.chmod(0o755)
    (tmp_path / "stored").write_text(json.dumps([OLD_SCRIPT] if stored else []))
    (tmp_path / "old.json").write_text(json.dumps(OLD_SCRIPT | {"data": OLD_SOURCE}))
    (tmp_path / "tmp").mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    env = {k: v for k, v in os.environ.items() if k not in ("SCRIPT_NAME", "PRIORITY")}
    env |= {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_FAIL": fail,
        "TMPDIR": str(tmp_path / "tmp"),
    }
    env |= extra_env or {}
    result = subprocess.run(
        ["bash", *bash_args, str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, calls.read_text().splitlines()


def test_upload_is_valid_for_past_periods(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    # The API answers 400 to a past start unless force=true is in the query.
    creates = [i for i, c in enumerate(calls) if "/pyscripts/scripts/?force=true" in c]
    assert len(creates) == 1, calls
    assert calls.index("openstack rating pyscript delete old-id") < creates[0]
    body = json.loads((tmp_path / "body").read_text())
    assert body["name"] == "infra-labs-rate"
    assert body["data"] == (SCRIPT.parent / "rate.py").read_text()
    assert datetime.fromisoformat(body["start"]) < datetime(2020, 1, 1)
    assert not any("test-token" in c for c in calls)


def test_token_is_sent_on_every_api_call(tmp_path: Path) -> None:
    _run(tmp_path)
    for call in ("list", "fetch", "create"):
        headers = (tmp_path / f"headers-{call}").read_text()
        assert headers == "X-Auth-Token: test-token\n"


@pytest.mark.parametrize("fail", ["", "create"])
@pytest.mark.parametrize(
    ("bash_args", "extra_env"),
    [(("-x",), {}), ((), {"SHELLOPTS": "xtrace"})],
    ids=["bash-x", "inherited"],
)
def test_token_is_not_logged_when_tracing(
    tmp_path: Path, fail: str, bash_args: tuple[str, ...], extra_env: dict[str, str]
) -> None:
    result, calls = _run(tmp_path, fail=fail, bash_args=bash_args, extra_env=extra_env)
    assert any("force=true" in c for c in calls)
    assert "+ " in result.stderr
    leaks = [
        line
        for line in (result.stdout + result.stderr).splitlines()
        if "test-token" in line
    ]
    assert leaks == []


def test_curl_ignores_user_config(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, fail="create")
    curls = [c for c in calls if c.startswith("curl ")]
    assert curls
    assert [c for c in curls if not c.startswith("curl -q ")] == []


@pytest.mark.parametrize("source", ["", "def broken(:\n"], ids=["empty", "syntax"])
def test_bad_rate_py_changes_nothing(tmp_path: Path, source: str) -> None:
    script = Path(shutil.copy(SCRIPT, tmp_path))
    (tmp_path / "rate.py").write_text(source)
    result, calls = _run(tmp_path, script=script)
    assert calls == []
    assert result.returncode == 1
    assert "ERROR: rate.py" in result.stdout


def test_creates_when_no_script_is_stored(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, stored=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any("pyscript delete" in c for c in calls)
    assert any("force=true" in c for c in calls)


def test_unreachable_api_keeps_existing_script(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, fail="list")
    assert result.returncode != 0
    assert not any("pyscript delete" in c for c in calls)


@pytest.mark.parametrize(
    ("fail", "status", "found"),
    [
        ("create", "HTTP 400", "previous script was restored"),
        ("restore", "HTTP 400", "restoring the previous script failed too"),
        ("delete-ignored", "HTTP 400", "old-id"),
        ("create-and-relist", "HTTP 000", "state is unknown"),
        ("create-empty-id", "HTTP 200", "previous script was restored"),
        ("create-wrong-start", "HTTP 000", "not the new one"),
    ],
)
def test_failed_create_is_reported(
    tmp_path: Path, fail: str, status: str, found: str
) -> None:
    result, calls = _run(tmp_path, fail=fail)
    assert result.returncode == 1
    assert status in result.stdout
    assert found in result.stdout.partition("create failed")[2]
    assert "re-run this script" in result.stdout
    assert "openstack rating module disable hashmap" not in calls


def test_create_with_lost_response_is_found_by_listing(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, fail="create-response-lost")
    assert "new-id" in result.stdout
    assert "no active rating script" not in result.stdout
    assert result.returncode == 0
    assert "openstack rating module disable hashmap" in calls
    assert _restores(calls) == []


def _restores(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("openstack rating pyscript create")]


def _saved_files(tmp_path: Path) -> list[Path]:
    return list((tmp_path / "tmp").iterdir())


def test_source_is_fetched_before_delete_and_removed_on_success(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    fetches = [i for i, c in enumerate(calls) if c.endswith("/pyscripts/scripts/old-id")]
    assert len(fetches) == 1, calls
    assert fetches[0] < calls.index("openstack rating pyscript delete old-id")
    assert _restores(calls) == []
    assert _saved_files(tmp_path) == []


@pytest.mark.parametrize("fail", ["fetch", "fetch-empty", "fetch-no-data"])
def test_unsaved_source_keeps_existing_script(tmp_path: Path, fail: str) -> None:
    result, calls = _run(tmp_path, fail=fail)
    assert result.returncode == 1
    assert "none was deleted" in result.stdout
    assert not any("pyscript delete" in c or "force=true" in c for c in calls)
    assert _restores(calls) == []
    assert _saved_files(tmp_path) == []


@pytest.mark.parametrize("fail", ["create", "restore"])
def test_rejected_create_restores_previous_script(tmp_path: Path, fail: str) -> None:
    result, calls = _run(tmp_path, fail=fail)
    assert result.returncode == 1
    [saved] = _saved_files(tmp_path)
    assert _restores(calls) == [f"openstack rating pyscript create infra-labs-rate {saved}"]
    assert (tmp_path / "restored").read_bytes() == OLD_SOURCE.encode()
    assert saved.read_bytes() == OLD_SOURCE.encode()
    assert saved.stat().st_mode & 0o777 == 0o600
    assert str(saved) in result.stdout
    assert ("do not reprocess" in result.stdout) == (fail == "create")


@pytest.mark.parametrize("fail", ["delete", "delete-ignored", "create-and-relist"])
def test_other_failures_keep_the_copy_without_restoring(tmp_path: Path, fail: str) -> None:
    result, calls = _run(tmp_path, fail=fail)
    assert result.returncode == 1
    assert _restores(calls) == []
    [saved] = _saved_files(tmp_path)
    assert saved.read_bytes() == OLD_SOURCE.encode()
    assert str(saved) in result.stdout


def test_failed_first_install_has_nothing_to_restore(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, fail="create", stored=False)
    assert result.returncode == 1
    assert "no active rating script" in result.stdout
    assert _restores(calls) == []
    assert _saved_files(tmp_path) == []


@pytest.mark.parametrize("fail", ["", "fetch", "delete", "create", "restore"])
def test_source_is_never_printed(tmp_path: Path, fail: str) -> None:
    result, calls = _run(tmp_path, fail=fail, bash_args=("-x",))
    assert any(c.endswith("/scripts/old-id") for c in calls)
    assert "old-source" not in result.stdout + result.stderr
    # A name from the new rate.py.
    assert "VCPU_RATE_HOUR" not in result.stdout + result.stderr
