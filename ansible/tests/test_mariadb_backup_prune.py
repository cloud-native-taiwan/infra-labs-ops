"""Tests for mariadb-backup-prune: it deletes backups, so check what it keeps."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "playbooks/files/mariadb-backup-prune.sh"


def _full(root: Path, epoch: int, complete: bool = True) -> str:
    name = f"full-01-01-2027-{epoch}"
    (root / name).mkdir()
    (root / name / "mysqlbackup.gz").write_text("data")
    if complete:
        (root / name / ".complete").touch()
    return name


def _incr(root: Path, epoch: int) -> str:
    name = f"incr-02-00-00-02-01-2027-since-01-01-2027-{epoch}"
    (root / name).mkdir()
    return name


def _prune(root: Path, last_full: str | None, keep: str = "2") -> subprocess.CompletedProcess:
    if last_full:
        (root / "last_full_file").write_text(f"/backup//{last_full}/mysqlbackup.gz\n")
    return subprocess.run(["bash", str(SCRIPT), str(root), keep], capture_output=True, text=True)


def _dirs(root: Path) -> set[str]:
    return {p.name for p in root.iterdir() if p.is_dir()}


def test_keeps_newest_chains_and_their_incrementals(tmp_path):
    _full(tmp_path, 100), _incr(tmp_path, 100)
    kept = {_full(tmp_path, 200), _incr(tmp_path, 200), _incr(tmp_path, 300)}
    newest = _full(tmp_path, 300, complete=False)
    (tmp_path / "unrelated-1").mkdir()
    result = _prune(tmp_path, newest)
    assert result.returncode == 0, result.stderr
    assert _dirs(tmp_path) == kept | {newest, "unrelated-1"}
    assert (tmp_path / newest / ".complete").exists()


def test_failed_fulls_do_not_push_out_good_ones(tmp_path):
    good = {_full(tmp_path, 100), _incr(tmp_path, 100)}
    failed = {_full(tmp_path, e, complete=False) for e in (200, 300, 400)}
    newest = _full(tmp_path, 500, complete=False)
    assert _prune(tmp_path, newest).returncode == 0
    assert _dirs(tmp_path) == good | failed | {newest}


def test_deletes_nothing_below_the_keep_count(tmp_path):
    newest = _full(tmp_path, 100, complete=False)
    orphan = _incr(tmp_path, 50)
    assert _prune(tmp_path, newest).returncode == 0
    assert _dirs(tmp_path) == {newest, orphan}


@pytest.mark.parametrize("keep", ["0", "", "x", "-1"])
def test_rejects_a_bad_keep_count(tmp_path, keep):
    names = {_full(tmp_path, e) for e in (100, 200, 300)}
    assert _prune(tmp_path, sorted(names)[-1], keep).returncode != 0
    assert _dirs(tmp_path) == names


@pytest.mark.parametrize("last_full", [None, "full-01-01-2027-999"])
def test_refuses_without_a_current_full(tmp_path, last_full):
    names = {_full(tmp_path, e) for e in (100, 200, 300)}
    assert _prune(tmp_path, last_full).returncode != 0
    assert _dirs(tmp_path) == names


def test_ignores_directories_that_are_not_kolla_backups(tmp_path):
    kept = {_full(tmp_path, e) for e in (100, 200)}
    others = {"full-copy-200", "full-copy-250+500", "full-manual-copy-50", "incr-archive-since-50"}
    for name in others:
        (tmp_path / name).mkdir()
        (tmp_path / name / ".complete").touch()
    assert _prune(tmp_path, "full-01-01-2027-200").returncode == 0
    assert _dirs(tmp_path) == kept | others


def test_refuses_when_the_current_full_is_not_the_newest(tmp_path):
    names = {_full(tmp_path, e) for e in (100, 200, 300)}
    assert _prune(tmp_path, "full-01-01-2027-100").returncode != 0
    assert _dirs(tmp_path) == names


def test_refuses_an_empty_current_full(tmp_path):
    names = {_full(tmp_path, e) for e in (100, 200, 300)}
    (tmp_path / "full-01-01-2027-300/mysqlbackup.gz").write_text("")
    assert _prune(tmp_path, "full-01-01-2027-300").returncode != 0
    assert _dirs(tmp_path) == names
