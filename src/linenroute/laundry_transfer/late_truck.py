"""迟车外拨安全护栏。

上界只使用关窗（当班截止日）之前已经成熟的迟车实绩：校准窗用于拟合，
回放窗独立核验。任一环缺少本店迟车实绩，或回放实绩超过校准上界，
本店迟车单据一律暂停外拨，避免拿当班或未来信息校准造成样本泄漏。
"""

from collections import defaultdict
from dataclasses import dataclass

LATE_TRUCK_ETA = 170
BOUND_QUANTILE = 0.85
MIN_CALIBRATION = 1


@dataclass(frozen=True, slots=True)
class LateTruckGuard:
    store: str
    bound: float | None
    calibration_size: int
    replay_size: int
    replay_peak: float | None
    allowed: bool
    reason: str

    def evidence(self):
        return {'门店': self.store, '允许迟车外拨': self.allowed, '缺口上界': self.bound,
                '校准迟车实绩': self.calibration_size, '回放迟车实绩': self.replay_size,
                '回放峰值': self.replay_peak, '判定原因': self.reason}


def is_late_truck(record):
    return record.truck_eta is not None and record.truck_eta >= LATE_TRUCK_ETA


def _late_outcomes(records):
    values = []
    for record in records:
        if not is_late_truck(record) or record.outcome is None or not record.observed:
            continue
        values.append(record.outcome)
    return values


def quantile_upper(values, coverage=BOUND_QUANTILE):
    # 与缺口覆盖环节一致的次序统计量取法：高位次序，确保上界不低估实绩。
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int((len(ordered) + 1) * coverage) - 1)
    return ordered[index]


def build_guards(calibration, replay):
    """按门店生成迟车外拨护栏。

    校准窗与回放窗都在当班窗口之前，回放样本不参与上界拟合，只做独立核验。
    """
    cal_by_store = defaultdict(list)
    replay_by_store = defaultdict(list)
    for record in calibration:
        cal_by_store[record.cohort].extend(_late_outcomes([record]))
    for record in replay:
        replay_by_store[record.cohort].extend(_late_outcomes([record]))

    guards = {}
    for store in sorted(set(cal_by_store) | set(replay_by_store)):
        cal_values = cal_by_store.get(store, [])
        replay_values = replay_by_store.get(store, [])
        if len(cal_values) < MIN_CALIBRATION:
            guards[store] = LateTruckGuard(store, None, len(cal_values), len(replay_values),
                                           max(replay_values, default=None), False,
                                           'LATE_CALIBRATION_MISSING')
            continue
        bound = quantile_upper(cal_values)
        if not replay_values:
            guards[store] = LateTruckGuard(store, bound, len(cal_values), 0, None, False,
                                           'LATE_REPLAY_MISSING')
            continue
        peak = max(replay_values)
        if peak > bound:
            guards[store] = LateTruckGuard(store, bound, len(cal_values), len(replay_values),
                                           peak, False, 'LATE_REPLAY_ABOVE_BOUND')
            continue
        guards[store] = LateTruckGuard(store, bound, len(cal_values), len(replay_values),
                                       peak, True, 'LATE_BOUND_VERIFIED')
    return guards


def guard_for(guards, store):
    return guards.get(store)
