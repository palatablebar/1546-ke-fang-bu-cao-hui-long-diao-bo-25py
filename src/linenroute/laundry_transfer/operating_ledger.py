from collections import defaultdict
from dataclasses import dataclass
from math import ceil, floor

from .late_truck import LATE_TRUCK_ETA

CAGE_SIZE = 12


@dataclass(frozen=True, slots=True)
class LinenNeed:
    store: str
    ticket: str
    units: int
    surplus: int
    last_minutes: int
    booked_units: int
    late: bool = False


def stock_position(row, guard=None):
    levels = row['measurements']
    clean = floor(levels['on_hand'])
    hold = ceil(levels['concert_rooms'] * 2)
    turnover = ceil(levels['checked_out'] * 1.6 + levels['towel_issue'])
    operational = turnover + hold
    before_laundry = max(0, operational - clean)
    predicted = max(0, ceil(row['estimate']))
    truck = ceil(levels['truck_eta']) if levels['truck_eta'] is not None else None
    earliest_room = 75 if hold else 115
    # Washed pieces are not credited before the scheduled room preparation.
    if truck is None:
        demand = max(before_laundry, predicted)
    else:
        demand = max(before_laundry, predicted) if truck >= earliest_room else before_laundry
    transferable = max(0, clean - operational - max(12, ceil(.07 * turnover)))
    transferable = floor(transferable * max(0, 1 - levels['wash_reject'] / 100))
    late = truck is not None and truck >= LATE_TRUCK_ETA
    if late and guard is not None and guard.bound is not None:
        # 迟车门店在安全量之外，还要留足本店迟车缺口上界，余量够整笼才发。
        transferable = max(0, transferable - ceil(guard.bound))
    return LinenNeed(row['zone'], row['key'], demand, transferable, earliest_room, hold, late)


def _donor_accounts(rows, guards):
    """按门店汇总可借量；多家争用时共用同一池，按确定顺序扣减。"""
    pool = defaultdict(list)
    receivers = []
    slips = []
    for entry in sorted(rows, key=lambda row: row['key']):
        if entry['unmeasured'] or entry['state'] in {'暂停', '人工判读'}:
            slips.append({'业务安排': '核验净衣库存或回车时间', '关联单据': entry['key'], '允许外拨': False})
            continue
        guard = guards.get(entry['zone']) if guards else None
        account = stock_position(entry, guard)
        if account.late and (guard is None or not guard.allowed):
            # 校准/回放缺实绩或回放实绩高于上界：暂停该店迟车外拨。
            reason = guard.reason if guard is not None else 'LATE_TRUCK_UNCALIBRATED'
            slips.append({'业务安排': '迟车外拨暂停', '关联单据': account.ticket, '门店': account.store,
                          '暂停原因': reason, '允许外拨': False})
        elif account.surplus and not account.units:
            # 迟车暂停只禁止外拨；本店若有缺口仍可作为接收方排队。
            pool[account.store].append([account.ticket, account.surplus])
        if account.units:
            receivers.append(account)
    return pool, receivers, slips


def operating_ledger(rows, guards=None):
    donations, receivers, slips = _donor_accounts(rows, guards)
    receivers = tuple({item.ticket: item for item in receivers}.values())
    for needed in sorted(receivers, key=lambda item: (item.last_minutes, -item.booked_units, -item.units, item.ticket)):
        remaining = needed.units
        # The sample records share the same urban depot. Slots are loaded as
        # multiples of twelve pieces per cage to keep packs sealed.
        for hotel in sorted(donations):
            if hotel == needed.store or not remaining:
                continue
            for donation in sorted(donations[hotel], key=lambda item: item[0]):
                sealed = min(donation[1] // CAGE_SIZE, remaining // CAGE_SIZE) * CAGE_SIZE
                if not sealed:
                    continue
                donation[1] -= sealed
                remaining -= sealed
                slips.append({'业务安排': '跨店封笼调拨', '关联单据': needed.ticket, '接收门店': needed.store,
                              '发出门店': hotel, '发出单据': donation[0], '计划件数': sealed,
                              '最晚备房分钟': needed.last_minutes, '已扣出借账': True})
        if remaining:
            slips.append({'业务安排': '等待洗房回告', '关联单据': needed.ticket, '接收门店': needed.store,
                          '尚缺件数': remaining, '原缺件数': needed.units, '团体预留件': needed.booked_units})
    slips.sort(key=lambda item: (item.get('业务安排', ''), item.get('关联单据', ''),
                                 item.get('发出单据', '')))
    return slips or [{'业务安排': '店内库存核查', '欠件清册': '全部满足本班预计需求'}]
