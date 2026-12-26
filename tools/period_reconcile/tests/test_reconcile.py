from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from period_reconcile.reconcile import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REFUSED,
    JobRunner,
    ReconcileOutcome,
    reconcile,
)
from period_reconcile.watermark import Watermark, load_watermark, save_watermark


def _now() -> datetime:
    # Mid-June 2026: newest closed monthly period is 2026-05.
    return datetime(2026, 6, 12, tzinfo=UTC)


class _Recorder:
    """Deterministic JobRunner that returns scripted exit codes per label."""

    def __init__(self, codes: dict[str, int]) -> None:
        self._codes = codes
        self.calls: list[str] = []

    def __call__(self, label: str) -> int:
        self.calls.append(label)
        return self._codes.get(label, EXIT_OK)


def _reconcile(wm_path: str, runner: JobRunner, max_backfill: int = 6) -> ReconcileOutcome:
    return reconcile(
        job="j",
        watermark_path=wm_path,
        run_period=runner,
        now=_now(),
        timezone="Asia/Taipei",
        max_backfill=max_backfill,
    )


def test_up_to_date_does_nothing(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-05", updated_at=_now())
    )
    runner = _Recorder({})
    outcome = _reconcile(wm_path, runner)
    assert outcome.exit_code == EXIT_OK
    assert runner.calls == []
    assert outcome.final_watermark == "2026-05"


def test_fresh_deploy_backfills_single_latest(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    runner = _Recorder({})
    outcome = _reconcile(wm_path, runner)
    assert runner.calls == ["2026-05"]
    assert outcome.exit_code == EXIT_OK
    assert outcome.succeeded == ("2026-05",)
    assert load_watermark(wm_path, "j").last_success_label == "2026-05"


def test_backfill_multiple_advances_watermark_each_step(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-02", updated_at=_now())
    )
    runner = _Recorder({})
    outcome = _reconcile(wm_path, runner)
    assert runner.calls == ["2026-03", "2026-04", "2026-05"]
    assert outcome.exit_code == EXIT_OK
    assert load_watermark(wm_path, "j").last_success_label == "2026-05"


def test_max_backfill_caps_the_run_oldest_first_but_not_the_backlog(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-01", updated_at=_now())
    )
    runner = _Recorder({})
    outcome = _reconcile(wm_path, runner, max_backfill=2)
    # Feb..May missed, capped to oldest 2.
    assert runner.calls == ["2026-02", "2026-03"]
    assert tuple(p.label for p in outcome.pending) == ("2026-04", "2026-05")


def test_rejects_bad_max_backfill(tmp_path: Path) -> None:
    runner = _Recorder({})
    with pytest.raises(ValueError, match="max_backfill"):
        _reconcile(str(tmp_path / "wm.json"), runner, max_backfill=0)
    assert runner.calls == []


def test_refused_stops_and_keeps_watermark(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-02", updated_at=_now())
    )
    # March succeeds, April refuses (freshness gate): stop, watermark at March.
    runner = _Recorder({"2026-04": EXIT_REFUSED})
    outcome = _reconcile(wm_path, runner)
    assert runner.calls == ["2026-03", "2026-04"]
    assert outcome.exit_code == EXIT_REFUSED
    assert outcome.succeeded == ("2026-03",)
    assert load_watermark(wm_path, "j").last_success_label == "2026-03"


def test_error_stops_and_keeps_watermark(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-02", updated_at=_now())
    )
    runner = _Recorder({"2026-03": EXIT_ERROR})
    outcome = _reconcile(wm_path, runner)
    assert runner.calls == ["2026-03"]
    assert outcome.exit_code == EXIT_ERROR
    assert load_watermark(wm_path, "j").last_success_label == "2026-02"


def test_error_after_success_keeps_partial_progress(tmp_path: Path) -> None:
    """An error mid-back-fill must not roll back already-succeeded periods."""
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-02", updated_at=_now())
    )
    runner = _Recorder({"2026-04": EXIT_ERROR})
    outcome = _reconcile(wm_path, runner)
    assert runner.calls == ["2026-03", "2026-04"]
    assert outcome.exit_code == EXIT_ERROR
    assert outcome.succeeded == ("2026-03",)
    assert load_watermark(wm_path, "j").last_success_label == "2026-03"


def test_unexpected_exit_code_treated_as_error(tmp_path: Path) -> None:
    wm_path = str(tmp_path / "wm.json")
    runner = _Recorder({"2026-05": 137})  # e.g. SIGKILL
    outcome = _reconcile(wm_path, runner)
    assert outcome.exit_code == EXIT_ERROR
    assert outcome.succeeded == ()


def test_resume_after_partial_backfill(tmp_path: Path) -> None:
    """Second pass resumes where the first stopped (idempotent reconcile)."""
    wm_path = str(tmp_path / "wm.json")
    save_watermark(
        wm_path, Watermark(job="j", last_success_label="2026-02", updated_at=_now())
    )
    # First pass: April refuses after March succeeds.
    _reconcile(wm_path, _Recorder({"2026-04": EXIT_REFUSED}))
    # Second pass: everything now succeeds; should start at April, not March.
    second = _Recorder({})
    outcome = _reconcile(wm_path, second)
    assert second.calls == ["2026-04", "2026-05"]
    assert outcome.exit_code == EXIT_OK
    assert load_watermark(wm_path, "j").last_success_label == "2026-05"
