from types import SimpleNamespace

import pytest

from berthwise.pipeline import run
from berthwise.tide_slices.resumption import ReleaseLedger
from berthwise.tide_slices.wind_windows import (
    WIND_ACTIVE,
    WIND_CONFLICT,
    WIND_FRESH,
    WIND_STABLE,
    wind_version_states,
)

POLICY = {"D-16": dict(standard_heading=0, cross_limit=28, min_visibility=900, installation="南转区")}


def hold(**changes):
    row = dict(key="W", harbor="南转区", begin=120, end=180, issued=10, gust_kn=30,
               visibility_m=1500, wind_from=90, level=1, revoked=False)
    row.update(changes)
    return row


def test_states_ignore_late_versions():
    reports = [hold(), hold(issued=150, level=2, revoked=True)]
    assert wind_version_states(reports, 100, POLICY)["南转区"].status == WIND_ACTIVE
    assert wind_version_states(reports, 150, POLICY)["南转区"].status == WIND_FRESH


def test_states_settle_after_stability_window():
    reports = [hold(), hold(issued=100, level=2, revoked=True)]
    assert wind_version_states(reports, 129, POLICY)["南转区"].status == WIND_FRESH
    assert wind_version_states(reports, 130, POLICY)["南转区"].status == WIND_STABLE


def test_same_version_conflict_marks_harbor():
    reports = [hold(), hold(wind_from=80)]
    state = wind_version_states(reports, 200, POLICY)["南转区"]
    assert state.status == WIND_CONFLICT and state.conflicts == ("W",)


def test_workbench_lists_releasable_ships_with_wind_evidence():
    result = run()
    stage = next(item for item in result["stages"] if item["title"] == "潮汐切片")
    release = stage["release"]
    assert release and all(row["shift"].startswith("本班@") for row in release)
    assert {row["call"] for row in release} == {row["call"] for row in result["rows"]}
    # 船清单与风限/潮窗证据并存，且复航记录带裁决依据。
    assert any("blocked_minutes" in row for row in stage["records"])
    assert all(row["basis"] and row["state"] for row in release)
    released = [row for row in release if row["release"]]
    assert released and all(row["release_from"] is not None and row["release_until"] is not None
                            for row in released)


def test_same_shift_rerun_is_stable_with_shared_ledger():
    ledger = ReleaseLedger()
    first = run(ledger=ledger)
    second = run(ledger=ledger)
    assert first == second
    stage = next(item for item in second["stages"] if item["title"] == "潮汐切片")
    calls = [row["call"] for row in stage["release"]]
    assert len(calls) == len(set(calls))
    stored = ledger.prior("本班@930")
    assert {row.call for row in stored} == {row["call"] for row in stage["release"] if row["release"]}
