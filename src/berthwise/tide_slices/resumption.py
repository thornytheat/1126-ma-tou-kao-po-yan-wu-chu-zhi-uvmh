"""风限复航：在潮汐切片上给出本班可复航放行的船清单。

口径：
- 只采信截面时点前发出的风限版本；晚到的风限记录不改已定的窗口。
- 同版冲突的航区整段不放行。
- 复航窗口必须装得下预测占泊上界；估不出上界的船只能转人工复核。
- 风限刚减弱就放行可能在下版预警回潮时二次中断，等通报稳定更稳但可能错失
  仅剩的潮窗；按剩余窗口、预测可信度与风限版本状态综合裁决。
"""

from dataclasses import asdict, dataclass
from math import ceil, isfinite
from threading import Lock

from .wind_windows import (
    WIND_CLEAR,
    WIND_CONFLICT,
    WIND_FRESH,
    WIND_OUTSIDE,
    WindPolicy,
    blocked_weather,
    intersect_wind_slot,
    wind_version_states,
)

RELEASE = "可复航放行"
RESTRICTED = "受限放行"
WAIT_STABLE = "等待通报稳定"
BLOCKED = "航区同版冲突"
NO_WINDOW = "窗口不足"
MANUAL = "人工复核"

COLUMN_LABELS = {
    'shift': '班次',
    'call': '航次',
    'berth': '复航泊位',
    'release_from': '放行起点',
    'release_until': '放行止点',
    'high': '占泊上界分',
    'slack': '窗口余量分',
    'wind': '风限版本状态',
    'confidence': '预测可信度',
    'state': '处置',
    'basis': '裁决依据',
    'release': '本班放行',
}

# 预测可信度只用模型外推距离与支撑样本，不与风限状态混用。
CONFIDENT_DISTANCE = 4.0
FULL_SUPPORT = 5


@dataclass(frozen=True, slots=True)
class ReleaseRecord:
    shift: str
    call: str
    berth: str | None
    release_from: int | None
    release_until: int | None
    high: int | None
    slack: int | None
    wind: str
    confidence: str
    state: str
    basis: str
    release: bool

    def __post_init__(self):
        if not isinstance(self.shift, str) or not self.shift.strip():
            raise ValueError("复航班次缺失")
        if not isinstance(self.call, str) or not self.call.strip():
            raise ValueError("复航航次缺失")
        if type(self.release) is not bool:
            raise ValueError("放行标记须为布尔值")
        if self.high is not None and (type(self.high) is not int or self.high < 0):
            raise ValueError("占泊上界分钟越界")
        if self.release:
            if not self.berth or self.release_from is None or self.release_until is None:
                raise ValueError("放行记录缺少泊位或放行时段")
            if self.release_from >= self.release_until:
                raise ValueError("放行时段反向")
        elif self.berth is not None or self.release_from is not None or self.release_until is not None:
            # 未放行记录可以携带“候选窗”供人工核对，但不得自称放行。
            if self.release_from is not None and self.release_until is not None and self.release_from >= self.release_until:
                raise ValueError("候选放行时段反向")

    def as_record(self) -> dict:
        return asdict(self)

    @classmethod
    def parse(cls, row: dict) -> "ReleaseRecord":
        try:
            return cls(
                shift=row["shift"], call=row["call"], berth=row["berth"],
                release_from=row["release_from"], release_until=row["release_until"],
                high=row["high"], slack=row["slack"], wind=row["wind"],
                confidence=row["confidence"], state=row["state"], basis=row["basis"],
                release=row["release"],
            )
        except (KeyError, TypeError) as error:
            raise ValueError(f"放行记录缺少业务字段 {error}") from error


def confidence_of(estimate) -> str:
    """预测可信度：仅由模型支撑与外推距离决定。"""
    if estimate is None or getattr(estimate, "manual", False):
        return "不足"
    support = getattr(estimate, "support", 0)
    distance = getattr(estimate, "distance", float("inf"))
    if support >= FULL_SUPPORT and distance <= CONFIDENT_DISTANCE:
        return "高"
    if support >= FULL_SUPPORT:
        return "中"
    return "不足"


def _aligned(minute: int, grain: int) -> int:
    return ((minute + grain - 1) // grain) * grain


def _need(high: float, grain: int) -> int:
    return max(grain, ceil(high / grain) * grain)


def _harbor_of(berth, policies):
    policy = policies.get(berth)
    return policy.installation if policy is not None else None


def _wind_label(state, start, stop, banned):
    """按窗口本身所在区间给出风限版本状态，避免整区状态误标。

    候选窗已切掉阻断时段，故只会落在稳定、刚变更或纯避让三种情形。
    """
    if state is None:
        return WIND_CLEAR
    if state.lifting_until(start, stop) is not None:
        return WIND_FRESH
    if banned:
        return WIND_OUTSIDE
    return WIND_CLEAR


def _fresh_until(state, start, stop):
    """若窗口落在风限刚解除/减弱的稳定期内，返回稳定时点。"""
    if state is None:
        return None
    return state.lifting_until(start, stop)


def _candidates(ship, windows, policies, states, high, asof, grain):
    """枚举装得下占泊上界的安全窗，并按可见风限切出不阻断的时段。

    同版冲突航区整段排除，不能从中挑选风值。
    """
    cursor = max(ship.eta, asof)
    need = _need(high, grain)
    conflict_seen = False
    eligible = False
    found = []
    for slot in windows:
        harbor = _harbor_of(slot.berth, policies)
        policy = policies.get(slot.berth)
        state = states.get(harbor)
        if state is not None and state.status == WIND_CONFLICT:
            conflict_seen = True
            continue
        eligible = True
        banned = blocked_weather(state.notices, policy) if (state is not None and policy is not None) else ()
        pieces = intersect_wind_slot(slot, banned, grain)
        for piece in pieces:
            start = _aligned(max(cursor, piece.start), grain)
            if start + need > piece.stop:
                continue
            found.append({
                "berth": slot.berth,
                "start": start,
                "stop": piece.stop,
                "harbor": harbor,
                "state": state,
                "wind": _wind_label(state, start, piece.stop, banned),
                "need": need,
                "slack": piece.stop - start - need,
                "cursor": cursor,
            })
    found.sort(key=lambda item: (item["start"], -item["slack"], item["berth"]))
    return found, (conflict_seen and not eligible)


def _is_fresh(item):
    return item["wind"] == WIND_FRESH


def decide(ship, windows, estimate, states, policies, asof, shift, grain=15):
    """对单船给出复航裁决。"""
    high = getattr(estimate, "high", None) if estimate is not None else None
    if estimate is None or getattr(estimate, "manual", False) or high is None or not isfinite(high) or high <= 0:
        # 估不出占泊上界：不给放行窗口，一律转人工复核。
        high_int = int(ceil(high)) if high is not None and isfinite(high) and high > 0 else None
        return ReleaseRecord(shift, ship.call, None, None, None, high_int, None,
                             WIND_CLEAR, confidence_of(estimate), MANUAL,
                             "预测占泊上界缺失或超分布，转人工复核", False)

    high_int = int(ceil(high))
    confidence = confidence_of(estimate)
    found, blocked_only = _candidates(ship, windows, policies, states, high, asof, grain)
    if not found:
        if blocked_only:
            return ReleaseRecord(shift, ship.call, None, None, None, high_int, None,
                                 WIND_CONFLICT, confidence, BLOCKED,
                                 "可用泊位均落在同版冲突航区，整段不放行", False)
        return ReleaseRecord(shift, ship.call, None, None, None, high_int, None,
                             WIND_CLEAR, confidence, NO_WINDOW,
                             "安全窗装不下预测占泊上界", False)

    stable = [item for item in found if not _is_fresh(item)]
    if stable:
        picked = stable[0]
        basis = ("风限版本稳定且窗口避开发限时段，装得下占泊上界"
                 if picked["wind"] == WIND_OUTSIDE
                 else "无生效风限，复航窗口装得下占泊上界")
        return _record(shift, ship.call, picked, high_int, picked["wind"], confidence,
                       RELEASE, basis, True)

    # 仅剩风限刚变更的窗口：先看等到稳定是否仍装得下，再按剩余窗口与可信度裁决。
    waitable = []
    for item in found:
        stable_from = _fresh_until(item["state"], item["start"], item["stop"])
        if stable_from is None:
            continue
        wait_start = _aligned(max(item["cursor"], stable_from), grain)
        if wait_start + item["need"] <= item["stop"]:
            waitable.append((wait_start, item))
    if waitable:
        wait_start, item = min(waitable, key=lambda pair: (pair[0], pair[1]["berth"]))
        waited = dict(item, start=wait_start, slack=item["stop"] - wait_start - item["need"])
        return _record(shift, ship.call, waited, high_int, WIND_FRESH, confidence,
                       WAIT_STABLE, "风限刚减弱，剩余潮窗仍能覆盖稳定等待期，暂不放行", False)

    picked = found[0]
    if confidence == "高":
        return _record(shift, ship.call, picked, high_int, WIND_FRESH, confidence, RESTRICTED,
                       "潮窗将闭且风限刚减弱，按高可信预测受限放行", True)
    return _record(shift, ship.call, picked, high_int, WIND_FRESH, confidence, MANUAL,
                   "潮窗将闭、风限版本未稳且预测可信度不足，转人工复核", False)


def _record(shift, call, picked, high, wind, confidence, state, basis, release):
    return ReleaseRecord(shift, call, picked["berth"], picked["start"], picked["stop"],
                         high, picked["slack"], wind, confidence, state, basis, release)


def release_plan(calls, open_windows, estimates, raw_notices, policy_by_berth, asof, shift, grain=15):
    """生成整班复航裁决清单（按航次排序，确定可复现）。"""
    if grain <= 0:
        raise ValueError("复航切分步长不能为零")
    if not isinstance(shift, str) or not shift.strip():
        raise ValueError("复航班次缺失")
    policies = {}
    for berth, settings in sorted(policy_by_berth.items()):
        policies[berth] = WindPolicy(**settings)
    states = wind_version_states(raw_notices, asof, policy_by_berth)
    records = []
    for ship in sorted(calls, key=lambda item: item.call):
        records.append(decide(ship, open_windows.get(ship.call, ()), estimates.get(ship.call),
                              states, policies, asof, shift, grain))
    return tuple(records)


def release_ledger(prior, planned):
    """同班次幂等台账：先写先得，重跑不重复也不改写既有放行记录。"""
    ledger = {}
    order = []
    for record in prior:
        key = (record.shift, record.call)
        if key not in ledger:
            ledger[key] = record
            order.append(key)
    for record in planned:
        if not record.release:
            continue
        key = (record.shift, record.call)
        if key in ledger:
            continue
        ledger[key] = record
        order.append(key)
    return tuple(ledger[key] for key in order)


class ReleaseLedger:
    """按班次保存已放行记录，先写先得，重跑不覆盖既有条目。

    台账只保存真正放行的记录；待稳定、人工复核等处置在每次重跑时重新裁决，
    不会占据台账、也不会被旧结论锁死。
    """

    def __init__(self):
        self._by_shift = {}
        self._lock = Lock()

    def prior(self, shift):
        with self._lock:
            return self._by_shift.get(shift, ())

    def record(self, shift, planned):
        """并入本班裁决；已存在的 (班次, 航次) 放行记录保持不变。"""
        with self._lock:
            merged = release_ledger(self._by_shift.get(shift, ()), planned)
            self._by_shift[shift] = merged
            return merged

    def shifts(self):
        with self._lock:
            return tuple(sorted(self._by_shift))


def reconciled(ledger, planned):
    """合并展示：台账放行记录优先，未被放行的处置照常列出。"""
    merged = {(record.shift, record.call): record for record in ledger}
    rows = list(ledger)
    for record in planned:
        if record.release:
            continue
        if (record.shift, record.call) in merged:
            continue
        rows.append(record)
    return tuple(sorted(rows, key=lambda record: (record.call, record.shift)))


def summarize(records) -> list[dict]:
    return [record.as_record() for record in records]
