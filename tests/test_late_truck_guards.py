from linenroute.laundry_transfer.late_truck import (
    LATE_TRUCK_ETA,
    LateTruckGuard,
    build_guards,
    is_late_truck,
    quantile_upper,
)
from linenroute.laundry_transfer.operating_ledger import CAGE_SIZE, operating_ledger, stock_position
from linenroute.linen_cages.contracts import LinenrouteRecord
from linenroute.pipeline import preview


def history_record(key, cohort, day, *, eta, outcome, observed=True):
    result_day = day + 3
    return LinenrouteRecord(key, cohort, day, day, 1, result_day, float(outcome), observed,
                            90, 200, eta, 30, 8, 20)


def guard(store, *, bound=100.0, allowed=True, reason='LATE_BOUND_VERIFIED', cal=3, replay=2, peak=90.0):
    return LateTruckGuard(store, bound, cal, replay, peak, allowed, reason)


def note(key, measures, *, zone='甲区', state='已分派', estimate=0):
    return {'key': key, 'zone': zone, 'state': state, 'estimate': estimate, 'hits': (),
            'unmeasured': [],
            'measurements': dict(zip(('checked_out', 'on_hand', 'truck_eta', 'towel_issue',
                                      'wash_reject', 'concert_rooms'), measures, strict=True))}


# ---------- 护栏校准：只认关窗前的迟车实绩，回放独立核验 ----------

def test_late_truck_flag_uses_frozen_eta_threshold():
    on_time = history_record('A', '机场店', 45, eta=LATE_TRUCK_ETA - 1, outcome=10)
    late = history_record('B', '机场店', 45, eta=LATE_TRUCK_ETA, outcome=10)
    assert not is_late_truck(on_time)
    assert is_late_truck(late)


def test_guard_requires_calibration_and_replay_late_outcomes():
    cal = [history_record('C1', '机场店', 45, eta=190, outcome=120)]
    guards = build_guards(cal, [])
    assert guards['机场店'].allowed is False
    assert guards['机场店'].reason == 'LATE_REPLAY_MISSING'

    replay = [history_record('R1', '机场店', 70, eta=190, outcome=80)]
    guards = build_guards([], replay)
    assert guards['机场店'].allowed is False
    assert guards['机场店'].reason == 'LATE_CALIBRATION_MISSING'


def test_replay_above_calibration_bound_suspends_late_lending():
    cal = [history_record(f'C{i}', '会展店', 45 + i, eta=190, outcome=100 + 10 * i) for i in range(4)]
    replay = [history_record('R1', '会展店', 70, eta=190, outcome=500)]
    guards = build_guards(cal, replay)
    assert guards['会展店'].allowed is False
    assert guards['会展店'].reason == 'LATE_REPLAY_ABOVE_BOUND'
    assert guards['会展店'].replay_peak == 500.0
    assert guards['会展店'].bound < 500.0


def test_verified_guard_uses_high_quantile_of_calibration_outcomes():
    cal = [history_record(f'C{i}', '滨江店', 45 + i, eta=190, outcome=v)
           for i, v in enumerate((40, 80, 120, 200, 300))]
    replay = [history_record('R1', '滨江店', 70, eta=190, outcome=150)]
    guards = build_guards(cal, replay)
    verified = guards['滨江店']
    assert verified.allowed is True
    assert verified.bound == quantile_upper([40, 80, 120, 200, 300])
    assert verified.bound == 300.0
    assert verified.reason == 'LATE_BOUND_VERIFIED'


def test_on_time_and_missing_outcome_records_never_enter_late_calibration():
    cal = [
        history_record('LATE', '机场店', 45, eta=190, outcome=120),
        history_record('ONTIME', '机场店', 46, eta=100, outcome=900),
        history_record('NOOUT', '机场店', 47, eta=195, outcome=0, observed=False),
    ]
    replay = [history_record('R1', '机场店', 70, eta=190, outcome=110)]
    guards = build_guards(cal, replay)
    assert guards['机场店'].calibration_size == 1
    assert guards['机场店'].bound == 120.0
    assert guards['机场店'].allowed is True


def test_guard_is_order_independent_and_reproducible():
    cal = [history_record(f'C{i}', '机场店', 45 + i, eta=190, outcome=100 + 11 * i) for i in range(5)]
    replay = [history_record(f'R{i}', '机场店', 70 + i, eta=190, outcome=90 + 5 * i) for i in range(3)]
    first = build_guards(cal, replay)
    second = build_guards(list(reversed(cal)), list(reversed(replay)))
    assert first == second


# ---------- 台账：迟车上界留存、整笼才发、暂停外拨 ----------

def test_late_donor_reserves_bound_on_top_of_safety_stock():
    # 大量净布草、低换洗：安全量后仍有富余，但迟车上界要先扣下。
    donor = note('D1', (10, 480, 190, 0, 0, 0), zone='机场店')
    receiver = note('R1', (60, 30, 120, 20, 0, 30), zone='会展店', estimate=900)
    open_guard = guard('机场店', bound=0.0)
    reserved_guard = guard('机场店', bound=200.0)
    unreserved = operating_ledger([donor, receiver], {'机场店': open_guard})
    guarded = operating_ledger([donor, receiver], {'机场店': reserved_guard})

    def moved(slips):
        return sum(s.get('计划件数', 0) for s in slips if s['业务安排'] == '跨店封笼调拨')

    assert moved(unreserved) > moved(guarded) > 0
    assert moved(guarded) % CAGE_SIZE == 0
    # 差额恰好是上界留存（整笼化）所致。
    assert moved(unreserved) - moved(guarded) == 12 * (200 // CAGE_SIZE)


def test_suspended_late_store_cannot_lend_but_can_still_receive():
    donor = note('D1', (10, 480, 190, 0, 0, 0), zone='会展店')
    receiver_a = note('RA', (60, 30, 120, 20, 0, 30), zone='机场店', estimate=200)
    blocked = guard('会展店', allowed=False, reason='LATE_REPLAY_ABOVE_BOUND')
    slips = operating_ledger([donor, receiver_a], {'会展店': blocked})
    assert any(s['业务安排'] == '迟车外拨暂停' and s['关联单据'] == 'D1'
               and s['暂停原因'] == 'LATE_REPLAY_ABOVE_BOUND' for s in slips)
    assert not any(s['业务安排'] == '跨店封笼调拨' for s in slips)
    assert any(s['业务安排'] == '等待洗房回告' and s['关联单据'] == 'RA' for s in slips)


def test_on_time_truck_keeps_legacy_lending_rule_without_bound_reserve():
    donor = note('D1', (10, 480, 100, 0, 0, 0), zone='会展店')
    receiver = note('R1', (60, 30, 120, 20, 0, 30), zone='机场店', estimate=200)
    blocked = guard('会展店', allowed=False, reason='LATE_REPLAY_ABOVE_BOUND')
    slips = operating_ledger([donor, receiver], {'会展店': blocked})
    transfers = [s for s in slips if s['业务安排'] == '跨店封笼调拨']
    assert transfers and all(s['计划件数'] % CAGE_SIZE == 0 for s in transfers)
    assert all(s['发出门店'] != s['接收门店'] for s in transfers)


def test_unknown_store_late_ticket_is_paused_without_calibration():
    donor = note('D1', (10, 480, 190, 0, 0, 0), zone='临时接管区')
    receiver = note('R1', (60, 30, 120, 20, 0, 30), zone='机场店', estimate=200)
    slips = operating_ledger([donor, receiver], {})
    assert any(s['业务安排'] == '迟车外拨暂停' and s['门店'] == '临时接管区' for s in slips)
    assert not any(s['业务安排'] == '跨店封笼调拨' for s in slips)


def test_bound_reserve_never_breaks_full_cage_rule():
    donor = note('D1', (10, 480, 190, 0, 0, 0), zone='机场店')
    receiver = note('R1', (60, 30, 120, 20, 0, 30), zone='会展店', estimate=200)
    slips = operating_ledger([donor, receiver], {'机场店': guard('机场店', bound=137.5)})
    transfers = [s for s in slips if s['业务安排'] == '跨店封笼调拨']
    assert transfers
    # 留存上界向上取整，剩余不足整笼的部分绝不发出。
    assert all(s['计划件数'] % CAGE_SIZE == 0 for s in transfers)
    position = stock_position(donor, guard('机场店', bound=137.5))
    # 实际封笼量不得超过扣减上界后的可发量。
    assert sum(s['计划件数'] for s in transfers) <= position.surplus


def test_shared_store_pool_splits_competing_receivers_deterministically():
    donor = note('D1', (10, 480, 100, 0, 0, 0), zone='机场店')
    rec_1 = note('RC1', (60, 40, 120, 20, 0, 30), zone='会展店', estimate=160)
    rec_2 = note('RC2', (60, 40, 120, 20, 0, 30), zone='滨江店', estimate=160)
    first = operating_ledger([donor, rec_2, rec_1])
    second = operating_ledger([rec_1, donor, rec_2])
    assert first == second
    transfers = [s for s in first if s['业务安排'] == '跨店封笼调拨']
    # 两个接收店争用同一出借池，借量之和不超过池中余量。
    assert sum(s['计划件数'] for s in transfers) <= 480
    assert {s['接收门店'] for s in transfers} == {'会展店', '滨江店'}


def test_ledger_is_reproducible_under_input_permutation():
    rows = [
        note('D1', (10, 480, 100, 0, 0, 0), zone='机场店'),
        note('D2', (12, 460, 90, 0, 0, 0), zone='会展店'),
        note('R1', (60, 30, 120, 20, 0, 30), zone='滨江店', estimate=220),
        note('R2', (70, 20, 190, 10, 0, 40), zone='机场店', estimate=260),
    ]
    guards = {'机场店': guard('机场店'), '会展店': guard('会展店'), '滨江店': guard('滨江店')}
    assert operating_ledger(rows, guards) == operating_ledger(list(reversed(rows)), guards)


def test_suspended_late_donor_remaining_stock_is_not_offered_to_anyone():
    donor = note('D1', (10, 480, 190, 0, 0, 0), zone='会展店')
    receiver = note('R1', (60, 30, 120, 20, 0, 30), zone='机场店', estimate=200)
    slips = operating_ledger([donor, receiver],
                             {'会展店': guard('会展店', allowed=False, reason='LATE_CALIBRATION_MISSING')})
    assert all(s.get('发出门店') != '会展店' for s in slips)


# ---------- 端到端：工作台输出护栏证据且结果可复现 ----------

def test_preview_publishes_late_truck_guard_evidence():
    report = preview()
    stage = report['sections'][6]
    evidence = [item for item in stage['records'] if '缺口上界' in item]
    assert evidence
    assert all(set(item) >= {'门店', '允许迟车外拨', '缺口上界', '校准迟车实绩', '回放迟车实绩', '判定原因'}
               for item in evidence)
    stores = {item['门店'] for item in evidence}
    assert {'机场店', '会展店', '滨江店'} <= stores


def test_preview_blocks_store_when_replay_peak_exceeds_bound():
    evidence = preview()['sections'][6]['records']
    blocked = next(item for item in evidence if item.get('判定原因') == 'LATE_REPLAY_ABOVE_BOUND')
    assert blocked['允许迟车外拨'] is False
    assert blocked['回放峰值'] > blocked['缺口上界']


def test_pipeline_reruns_are_identical_with_guards():
    assert preview() == preview()


def test_live_late_outcome_cannot_leak_into_calibrated_bound():
    # 当班迟车单即使提前回传实绩，也不允许进入关窗前的校准/回放样本。
    from linenroute.pipeline import execute, open_fixture

    dataset = open_fixture()
    entries = [dict(row) for row in dataset['records']]
    live_late = next(row for row in entries
                     if row['day'] >= 88 and row.get('truck_eta') is not None
                     and row['truck_eta'] >= LATE_TRUCK_ETA and row['outcome'] is None)
    live_late['result_day'] = dataset['as_of'] - 1
    live_late['outcome'] = 9999.0

    def guard_table(report):
        return [item for item in report['sections'][6]['records'] if '缺口上界' in item]

    before = preview()
    after = execute(entries)
    assert guard_table(before) == guard_table(after)
    assert after['sections'][6]['operating_rows'] == before['sections'][6]['operating_rows']
