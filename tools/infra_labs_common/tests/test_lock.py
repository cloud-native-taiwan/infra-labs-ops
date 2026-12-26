from __future__ import annotations

from pathlib import Path

import pytest

from infra_labs_common.lock import LockHeld, exclusive_lock


def test_lock_acquires_and_releases(tmp_path: Path) -> None:
    path = str(tmp_path / "lock")
    with exclusive_lock(path):
        pass
    # Re-acquirable after release.
    with exclusive_lock(path):
        pass


def test_lock_held_blocks_second_acquire(tmp_path: Path) -> None:
    path = str(tmp_path / "lock")
    with exclusive_lock(path), pytest.raises(LockHeld), exclusive_lock(path):
        pass


def test_lock_creates_parent_dir(tmp_path: Path) -> None:
    path = str(tmp_path / "nested" / "dir" / "lock")
    with exclusive_lock(path):
        assert Path(path).exists()


def test_lock_refuses_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "lock"
    link.symlink_to(target)
    with pytest.raises(OSError), exclusive_lock(str(link)):
        pass
    assert target.read_text(encoding="utf-8") == "keep"
