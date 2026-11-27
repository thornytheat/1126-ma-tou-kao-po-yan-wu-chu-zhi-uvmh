from types import SimpleNamespace

import pytest

from berthwise.tide_slices.contracts import Opening
from berthwise.tide_slices.resumption import (
    BLOCKED,
    MANUAL,
    NO_WINDOW,
    RELEASE,
    RESTRICTED,
    WAIT_STABLE,
    ReleaseLedger,
    ReleaseRecord,
    confidence_of,
    decide,
    reconciled,
    release_ledger,
    release_plan,
)
from berthwise.tide_slices.wind_windows import WindPolicy, wind_version_states

POLICY = {"D-16": dict(standard_heading=0, cross_limit=28, min_visibility=900, installation="南转区")}
POLICIES = {"D-16": WindPolicy(**POLICY["D-16"])}


def ship(call="PAC-1", eta=100):
    return SimpleNamespace(call=call, eta=eta)


def estimate(high=60, manual=False, support=7, distance=1.0):
    return SimpleNamespace(high=high, expected=high - 5, manual=manual, support=support, distance=distance)


def hold(key="W", harbor="南转区", begin=120, end=180, issued=10, gust_kn=30,
         visibility_m=1500, wind_from=90, level=1, revoked=False):
    return dict(key=key, harbor=harbor, begin=begin, end=end, issued=issued,
                gust_kn=gust_kn, visibility_m=visibility_m, wind_from=wind_from,
                level=level, revoked=revoked)


def run_decide(windows, notices, est, now=100, grain=15):
    states = wind_version_states(notices, now, POLICY)
    return decide(ship(), windows, est, states, POLICIES, now, "本班", grain)


def test_late_wind_revision_does_not_rewrite_window():
    # 截面之后才发出的解除版本不回溯：截面仍按生效中的风限处理。
    notices = [hold(issued=10), hold(issued=150, level=2, revoked=True)]
    windows = (Opening("D-16", 120, 240, 1.0, 3),)
    assert run_decide(windows, notices, estimate(high=75), now=100).state == NO_WINDOW
    released = run_decide(windows, notices, estimate(high=45), now=100)
    assert released.state == RELEASE and released.release_from == 180
    # 同一批记录在解除版本可见后才按解除处理（解除刚满、潮窗将闭，按高可信受限放行）。
    settled = run_decide(windows, notices, estimate(high=75), now=150)
    assert settled.release and settled.state in {RELEASE, RESTRICTED}


def test_same_version_conflict_blocks_whole_harbor_section():
    conflicting = [hold(), hold(wind_from=80)]
    windows = (Opening("D-16", 120, 300, 1.0, 3), Opening("D-16", 300, 420, 1.0, 3))
    result = run_decide(windows, conflicting, estimate(high=30))
    assert result.state == BLOCKED and not result.release
    assert result.berth is None


def test_conflict_harbor_does_not_leak_into_other_sections():
    # 同版冲突只锁对应航区，其他航区窗口照常放行。
    policy = dict(POLICY)
    policy["D-21"] = dict(standard_heading=0, cross_limit=28, min_visibility=900, installation="东进港")
    notices = [hold(harbor="南转区"), hold(key="X", harbor="南转区", wind_from=80)]
    windows = (Opening("D-21", 120, 300, 1.0, 3),)
    states = wind_version_states(notices, 200, policy)
    result = decide(ship(), windows, estimate(high=60), states,
                    {key: WindPolicy(**value) for key, value in policy.items()}, 200, "本班")
    assert result.state == RELEASE


def test_window_must_fit_predicted_upper_bound():
    notices = []
    windows = (Opening("D-16", 120, 180, 1.0, 3),)
    fails = run_decide(windows, notices, estimate(high=75))
    assert fails.state == NO_WINDOW
    fits = run_decide(windows, notices, estimate(high=60))
    assert fits.state == RELEASE and fits.release_until - fits.release_from >= 60


def test_unknown_upper_bound_goes_manual():
    notices = []
    windows = (Opening("D-16", 120, 300, 1.0, 3),)
    result = run_decide(windows, notices, estimate(high=60, manual=True))
    assert result.state == MANUAL and not result.release
    assert confidence_of(estimate(manual=True)) == "不足"
    missing = decide(ship(), windows, None, {}, POLICIES, 100, "本班")
    assert missing.state == MANUAL and missing.release is False


def test_fresh_lift_waits_when_remaining_tide_still_covers_stability():
    # 风限刚在 issued=90 解除；稳定需到 120，窗口起点落在稳定期内且足够长，应等稳定。
    notices = [hold(issued=10), hold(begin=90, end=300, issued=90, level=2, revoked=True)]
    windows = (Opening("D-16", 105, 300, 1.0, 3),)
    result = run_decide(windows, notices, estimate(high=60), now=100)
    assert result.state == WAIT_STABLE and not result.release
    assert result.release_from >= 120


def test_fresh_lift_releases_when_tide_closing_and_confidence_high():
    # 稳定期 90+30=120，窗口只有 105-135，装不下稳定等待，按高可信受限放行。
    notices = [hold(issued=10), hold(begin=90, end=300, issued=90, level=2, revoked=True)]
    windows = (Opening("D-16", 100, 150, 1.0, 3),)
    result = run_decide(windows, notices, estimate(high=45, distance=1.0), now=99)
    assert result.state == RESTRICTED and result.release


def test_fresh_lift_manual_when_tide_closing_and_confidence_low():
    notices = [hold(issued=10), hold(begin=90, end=300, issued=90, level=2, revoked=True)]
    windows = (Opening("D-16", 100, 150, 1.0, 3),)
    result = run_decide(windows, notices, estimate(high=45, distance=9.0, support=7), now=99)
    assert result.state == MANUAL and not result.release


def test_settled_lift_releases_normally():
    notices = [hold(issued=10), hold(issued=40, level=2, revoked=True)]
    windows = (Opening("D-16", 100, 240, 1.0, 3),)
    result = run_decide(windows, notices, estimate(high=60), now=100)
    assert result.state == RELEASE and result.release


def test_rerun_is_idempotent_and_never_rewrites_release_records():
    planned = release_plan([ship("PAC-1"), ship("PAC-2", eta=140)],
                           {"PAC-1": (Opening("D-16", 120, 300, 1.0, 3),),
                            "PAC-2": (Opening("D-16", 200, 380, 1.0, 3),)},
                           {"PAC-1": estimate(high=60), "PAC-2": estimate(high=60)},
                           [], POLICY, 100, "本班")
    first = release_ledger((), planned)
    again = release_ledger(first, release_plan(
        [ship("PAC-1"), ship("PAC-2", eta=140)],
        {"PAC-1": (Opening("D-16", 120, 300, 1.0, 3),),
         "PAC-2": (Opening("D-16", 200, 380, 1.0, 3),)},
        {"PAC-1": estimate(high=90), "PAC-2": estimate(high=60)},
        [], POLICY, 100, "本班"))
    assert again == first  # 既有放行记录不被改写
    assert len({(row.shift, row.call) for row in again}) == len(again)

    later = release_plan([ship("PAC-1"), ship("PAC-2", eta=140), ship("PAC-3", eta=160)],
                         {"PAC-1": (Opening("D-16", 120, 300, 1.0, 3),),
                          "PAC-2": (Opening("D-16", 200, 380, 1.0, 3),),
                          "PAC-3": (Opening("D-16", 260, 440, 1.0, 3),)},
                         {"PAC-1": estimate(high=60), "PAC-2": estimate(high=60),
                          "PAC-3": estimate(high=60)}, [], POLICY, 100, "本班")
    merged = release_ledger(first, later)
    assert len(merged) == 3
    assert next(row for row in merged if row.call == "PAC-1") == first[0]


def test_only_released_records_enter_ledger():
    prior = (ReleaseRecord("本班", "PAC-1", "D-16", 120, 180, 60, 0, RELEASE, "高", RELEASE, "basis", True),)
    held = ReleaseRecord("本班", "PAC-2", None, None, None, 60, None, "无生效风限", "高", NO_WINDOW, "basis", False)
    ledger = release_ledger(prior, (held,))
    assert ledger == prior


def test_invalid_shift_and_grain_rejected():
    with pytest.raises(ValueError, match="班次"):
        release_plan([], {}, {}, [], POLICY, 100, " ")
    with pytest.raises(ValueError, match="步长"):
        release_plan([], {}, {}, [], POLICY, 100, "本班", grain=0)


def test_ledger_keeps_released_and_reconciles_held_rows():
    ledger = ReleaseLedger()
    first = release_plan([ship("PAC-1")],
                         {"PAC-1": (Opening("D-16", 120, 300, 1.0, 3),)},
                         {"PAC-1": estimate(high=60)}, [], POLICY, 100, "本班")
    ledger.record("本班", first)
    # 重跑出现新船但上界重复变化，已放行的 PAC-1 不变。
    rerun = release_plan([ship("PAC-1"), ship("PAC-9", eta=200)],
                         {"PAC-1": (Opening("D-16", 120, 300, 1.0, 3),),
                          "PAC-9": (Opening("D-16", 260, 440, 1.0, 3),)},
                         {"PAC-1": estimate(high=120), "PAC-9": estimate(high=60)},
                         [], POLICY, 100, "本班")
    merged = ledger.record("本班", rerun)
    assert {row.call for row in merged} == {"PAC-1", "PAC-9"}
    assert next(row for row in merged if row.call == "PAC-1") == first[0]
    rows = reconciled(merged, rerun)
    assert [row.call for row in rows] == ["PAC-1", "PAC-9"]


def test_reconciled_surfaces_held_rows_beyond_ledger():
    planned = release_plan([ship("PAC-1")],
                           {"PAC-1": (Opening("D-16", 100, 150, 1.0, 3),)},
                           {"PAC-1": estimate(high=200)}, [], POLICY, 100, "本班")
    assert planned[0].state == NO_WINDOW
    rows = reconciled((), planned)
    assert rows == planned and not rows[0].release


def test_release_record_validates_released_shape():
    with pytest.raises(ValueError, match="泊位"):
        ReleaseRecord("本班", "PAC-1", None, None, None, 60, None, RELEASE, "高", RELEASE, "b", True)
    with pytest.raises(ValueError, match="反向"):
        ReleaseRecord("本班", "PAC-1", "D-16", 180, 120, 60, 0, RELEASE, "高", RELEASE, "b", True)
