from dataclasses import dataclass
from math import isfinite, radians, sin
from collections import defaultdict
from .contracts import Opening

# 风限通报视为“稳定”所需的最短可见时长（分钟）。更年轻的版本仍可能
# 被下一版预警推翻，复航裁决需要据此区分“刚减弱”与“已稳定”。
STABLE_WINDOW_MINUTES = 30

WIND_STABLE = "风限通报稳定"
WIND_FRESH = "风限刚变更"
WIND_ACTIVE = "风限生效中"
WIND_OUTSIDE = "窗口在风限时段外"
WIND_CLEAR = "无生效风限"
WIND_CONFLICT = "同版冲突"

@dataclass(frozen=True,slots=True)
class WeatherHold:
    key: str
    harbor: str
    begin: int
    end: int
    issued: int
    gust_kn: float
    visibility_m: int
    wind_from: int
    level: int
    revoked: bool

    def __post_init__(self):
        if self.begin>=self.end or not self.key or not self.harbor:
            raise ValueError("气象通知缺少正确时段或航区")
        if not isfinite(self.gust_kn) or not 0<=self.gust_kn<=120:
            raise ValueError("阵风测值非法")
        if not 0<=self.visibility_m<=30000 or not 0<=self.wind_from<360 or self.level<1:
            raise ValueError("气象观测范围或修订有误")

@dataclass(frozen=True, slots=True)
class WindPolicy:
    standard_heading: int
    cross_limit: float
    min_visibility: int
    installation: str

    def __post_init__(self):
        if not 0<=self.standard_heading<360 or not 0<self.cross_limit<=120 or self.min_visibility<0:
            raise ValueError("引航风限配置有误")

def _visible_by_harbor(raw_data, cutoff):
    grouped=defaultdict(lambda: defaultdict(list))
    for raw in raw_data:
        report=WeatherHold(**raw)
        if report.issued<=cutoff:
            grouped[report.harbor][report.key].append(report)
    return grouped

def _resolve_key(reports):
    """取该通报键在可见版本中的最高级；同版内容不一致视为冲突。"""
    revision=max(r.level for r in reports)
    entries={r for r in reports if r.level==revision}
    if len(entries)>1:
        return None,revision
    return next(iter(entries)),revision

def _is_blocking(notice, policies):
    return (not notice.revoked) and any(blocked_weather((notice,),policy) for policy in policies)

@dataclass(frozen=True, slots=True)
class WindLift:
    key: str
    begin: int
    end: int
    issued: int

    @property
    def stable_from(self):
        return self.issued+STABLE_WINDOW_MINUTES

@dataclass(frozen=True, slots=True)
class WindState:
    harbor: str
    status: str
    notices: tuple[WeatherHold, ...]
    revision: int | None
    newest_issued: int | None
    conflicts: tuple[str, ...]
    fresh_lifts: tuple[WindLift, ...]

    def lifting_until(self, begin, end):
        """返回与给定时段相交、且尚未走完稳定窗的解除时点；否则 None。"""
        marks=[lift.stable_from for lift in self.fresh_lifts
               if begin<lift.end and lift.begin<end and begin<lift.stable_from]
        return max(marks) if marks else None

def _fresh_lifts(reports, policies, cutoff):
    """可见版本里最近把阻断风限解除或减弱到不阻断、且不足稳定窗的航段。"""
    ordered=sorted(reports,key=lambda row:(row.issued,row.level))
    if not ordered:
        return ()
    latest=ordered[-1]
    if cutoff-latest.issued>=STABLE_WINDOW_MINUTES:
        return ()
    if _is_blocking(latest,policies):
        return ()
    earlier=[row for row in ordered if row.issued<latest.issued]
    if not earlier:
        return ()
    before,_=_resolve_key(earlier)
    if before is None or not _is_blocking(before,policies):
        return ()
    return (WindLift(latest.key,latest.begin,latest.end,latest.issued),)

def _harbor_policies(harbor, policy_by_berth):
    return tuple(WindPolicy(**settings) for settings in
                 (policy_by_berth[key] for key in sorted(policy_by_berth))
                 if settings["installation"]==harbor)

def wind_version_states(raw_data, cutoff, policy_by_berth):
    """按截面解析各航区可见风限版本，晚到记录不回溯改窗。

    同版冲突的航区整段标记为不可放行；解除或减弱不足稳定窗的航段单列。
    """
    grouped=_visible_by_harbor(raw_data,cutoff)
    states={}
    for harbor,kbylist in sorted(grouped.items()):
        policies=_harbor_policies(harbor,policy_by_berth)
        conflicts=[]
        notices=[]
        lifts=[]
        revision=None
        all_rows=[]
        for key,reports in sorted(kbylist.items()):
            all_rows.extend(reports)
            current,rev=_resolve_key(reports)
            revision=rev if revision is None else max(revision,rev)
            if current is None:
                conflicts.append(key)
                continue
            if not current.revoked:
                notices.append(current)
            lifts.extend(_fresh_lifts(reports,policies,cutoff))
        issued=[row.issued for row in all_rows]
        newest=max(issued) if issued else None
        fresh=tuple(sorted(set(lifts),key=lambda item:(item.issued,item.key)))
        if conflicts:
            status=WIND_CONFLICT
        elif any(_is_blocking(row,policies) for row in notices):
            status=WIND_ACTIVE
        elif fresh:
            status=WIND_FRESH
        elif all_rows:
            status=WIND_STABLE
        else:
            status=WIND_CLEAR
        states[harbor]=WindState(harbor,status,tuple(sorted(notices,key=lambda row:(row.begin,row.end,row.key))),
                                 revision,newest,tuple(conflicts),fresh)
    return states

def accepted_notices(raw_data, cutoff):
    revisions=defaultdict(list)
    for raw in raw_data:
        report=WeatherHold(**raw)
        if report.issued<=cutoff:
            revisions[(report.harbor,report.key)].append(report)
    notices=defaultdict(list)
    for (harbor,key),reports in sorted(revisions.items()):
        revision=max(r.level for r in reports)
        entries={r for r in reports if r.level==revision}
        if len(entries)>1:
            raise ValueError(f"同版本引航预警冲突 {harbor}/{key}")
        current=next(iter(entries))
        if not current.revoked:
            notices[harbor].append(current)
    return {key:tuple(sorted(rows,key=lambda row:(row.begin,row.end,row.key))) for key,rows in sorted(notices.items())}

def across_berth(gust,wind_heading,berth_heading):
    angle=(wind_heading-berth_heading)%180
    return abs(gust*sin(radians(angle)))

def blocked_weather(reports, policy):
    rejected=[]
    for row in reports:
        gale=across_berth(row.gust_kn,row.wind_from,policy.standard_heading)
        code=[]
        if gale>policy.cross_limit:
            code.append("横风")
        if row.visibility_m<policy.min_visibility:
            code.append("能见度")
        if code:
            rejected.append({"begin":row.begin,"end":row.end,"notice":row.key,
                             "reasons":tuple(code),"crosswind_kn":round(gale,3),"berth_group":policy.installation})
    return tuple(rejected)

def intersect_wind_slot(slot, banned, grain):
    if grain<=0:
        raise ValueError("安全泊位切分步长不能为零")
    cells=[]
    for start in range(slot.start,slot.stop,grain):
        stop=min(start+grain,slot.stop)
        if any(start<r["end"] and r["begin"]<stop for r in banned):
            continue
        if cells and cells[-1][1]==start:
            cells[-1]=(cells[-1][0],stop)
        else:
            cells.append((start,stop))
    return tuple(Opening(slot.berth,begin,end,slot.tide_margin,slot.cranes) for begin,end in cells)

def adjust_weather(open_windows, records, policy_by_berth, asof, grain=15):
    if grain<=0:
        raise ValueError("安全泊位切分步长不能为零")
    states=wind_version_states(records,asof,policy_by_berth)
    reductions={}
    conflicts={}
    for berth,settings in sorted(policy_by_berth.items()):
        spec=WindPolicy(**settings)
        state=states.get(spec.installation)
        if state is not None and state.status==WIND_CONFLICT:
            # 同版冲突的航区整段不放行，不能挑一版风值。
            conflicts[berth]=tuple(state.conflicts)
            reductions[berth]=()
        else:
            reductions[berth]=blocked_weather(state.notices if state else (),spec)
    after={}
    incidents=[]
    for call,windows in sorted(open_windows.items()):
        choices=[]
        for slot in windows:
            if slot.berth in conflicts:
                lost=slot.stop-slot.start
                incidents.append({"call":call,"berth":slot.berth,"blocked_minutes":lost,
                                  "notices":sorted(conflicts[slot.berth]),"reasons":("同版冲突",)})
                continue
            allowed=intersect_wind_slot(slot,reductions.get(slot.berth,()),grain)
            choices.extend(allowed)
            lost=(slot.stop-slot.start)-sum(item.stop-item.start for item in allowed)
            if lost:
                evidence=[row for row in reductions[slot.berth] if slot.start<row["end"] and row["begin"]<slot.stop]
                incidents.append({"call":call,"berth":slot.berth,"blocked_minutes":lost,
                                  "notices":sorted({row["notice"] for row in evidence})})
        after[call]=tuple(choices)
    return after,incidents
