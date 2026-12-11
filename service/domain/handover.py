"""核查交班卷：按班登记差灯根数，切分格次并受理查灯申请。

一个班只保留一个当前差灯根数：同班重复核查照原样返回，更正归到它指明的班。
交班纸把一卷连续班切成若干连续格，每格写格内最小值与最大值，格宽（最大值减
最小值）就是巡查队为这些班多备的灯工时。分格优先压低全卷总工，再压低单班
（单格）最大余量；任一分格若能让一头少备而另一头不多备，就必须继续改纸。
"""
import json
from bisect import bisect_right

from ..codec import encode
from ..errors import ServiceError
from .releases import fields, integer, key

SCROLL_SIZE = 24
DEFAULT_CELLS = 2


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS handover_scroll (
        id TEXT PRIMARY KEY, first_shift INTEGER NOT NULL, cell_count INTEGER NOT NULL,
        total_extra INTEGER NOT NULL, max_extra INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 0,
        cutoffs TEXT NOT NULL, cells TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS shift_check (
        shift_no INTEGER PRIMARY KEY, lamps INTEGER NOT NULL,
        original_received INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS shift_check_history (
        sequence INTEGER PRIMARY KEY, shift_no INTEGER NOT NULL, lamps INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('check','correction')),
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS lamp_requests (
        id TEXT PRIMARY KEY, shift_no INTEGER NOT NULL, threshold INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('dispatched','closed','waiting')),
        decided_by TEXT NOT NULL CHECK(decided_by IN ('sheet','original')),
        scroll_id TEXT REFERENCES handover_scroll(id), cell_index INTEGER,
        cell_min INTEGER, cell_max INTEGER, dispatched INTEGER NOT NULL DEFAULT 0,
        empty_run INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_lamp_requests_shift ON lamp_requests(shift_no)")
    db.execute("""CREATE TABLE IF NOT EXISTS handover_state (
        name TEXT PRIMARY KEY CHECK(name='active_scroll'), value TEXT
    )""")


# ---------------------------------------------------------------- 纯分格计算

def choose_partition(values, cell_count):
    """返回 (格切点起点列表, 各格 (最小,最大), 总余量, 单格最大余量)。

    比较键依次为总工、最大格宽、切点位置；切点靠左优先，等价于在总工与最大
    余量都不变时把班尽量留在后格，保证不存在“一头少备、另一头不多备”的改法。
    """
    n = len(values)
    if not 1 <= cell_count <= n:
        raise ValueError("Cell count must be between 1 and the number of shifts")
    costs = [[0] * (n + 1) for _ in range(n)]
    for left in range(n):
        lo = hi = values[left]
        for right in range(left + 1, n + 1):
            value = values[right - 1]
            lo = min(lo, value)
            hi = max(hi, value)
            costs[left][right] = hi - lo
    # dp[p][i]：前 i 个班切 p 格的最优 (总工, 最大格宽, 切点元组)。
    dp = [[None] * (n + 1) for _ in range(cell_count + 1)]
    dp[0][0] = (0, 0, ())
    for pieces in range(1, cell_count + 1):
        for i in range(pieces, n + 1):
            best = None
            for j in range(pieces - 1, i):
                previous = dp[pieces - 1][j]
                if previous is None:
                    continue
                width = costs[j][i]
                candidate = (previous[0] + width, max(previous[1], width),
                             previous[2] + (j,))
                if best is None or candidate < best:
                    best = candidate
            dp[pieces][i] = best
    total, widest, starts = dp[cell_count][n]
    bounds = [*starts, n]
    cells = []
    for index in range(cell_count):
        segment = values[bounds[index]:bounds[index + 1]]
        cells.append((min(segment), max(segment)))
    return list(starts), cells, total, widest


def minimum_extra_for_narrower(values, cell_count, base_total, base_widest):
    """把单格最大余量再压一根时，全卷至少多备的总工；办不到返回 None。"""
    target = base_widest - 1
    if target < 0:
        return None
    n = len(values)
    costs = [[0] * (n + 1) for _ in range(n)]
    for left in range(n):
        lo = hi = values[left]
        for right in range(left + 1, n + 1):
            value = values[right - 1]
            lo = min(lo, value)
            hi = max(hi, value)
            costs[left][right] = hi - lo
    infinity = 10**18
    dp = [[infinity] * (n + 1) for _ in range(cell_count + 1)]
    dp[0][0] = 0
    for pieces in range(1, cell_count + 1):
        for i in range(pieces, n + 1):
            best = infinity
            for j in range(pieces - 1, i):
                width = costs[j][i]
                if width <= target:
                    best = min(best, dp[pieces - 1][j] + width)
            dp[pieces][i] = best
    achievable = dp[cell_count][n]
    if achievable == infinity:
        return None
    return achievable - base_total


# ---------------------------------------------------------------- 班登记

def record_shift(db, data, *, correction):
    fields(data, ("shift", "lamps"))
    shift_no = integer(data["shift"], 1)
    lamps = integer(data["lamps"], 0)
    existing = db.execute("SELECT lamps FROM shift_check WHERE shift_no=?", (shift_no,)).fetchone()
    kind = "correction" if correction else "check"
    if existing is not None and not correction:
        # 同班照原样核查多少次都算一班。
        return {"shift": shift_no, "lamps": existing["lamps"], "changed": False, "deduped": True}
    changed = existing is None or existing["lamps"] != lamps
    db.execute("""INSERT INTO shift_check(shift_no,lamps) VALUES(?,?)
                  ON CONFLICT(shift_no) DO UPDATE SET lamps=excluded.lamps,
                      updated_at=CURRENT_TIMESTAMP""", (shift_no, lamps))
    db.execute("INSERT INTO shift_check_history(shift_no,lamps,kind) VALUES(?,?,?)",
               (shift_no, lamps, kind))
    return {"shift": shift_no, "lamps": lamps, "changed": changed,
            "deduped": not changed and not correction}


def record_check(db, data):
    return record_shift(db, data, correction=False)


def record_correction(db, data):
    return record_shift(db, data, correction=True)


def shift_history(db, data):
    fields(data, ("shift",), ("limit",))
    shift_no = integer(data["shift"], 1)
    limit = integer(data.get("limit", 24), 1, 100)
    rows = db.execute("""SELECT shift_no,lamps,kind,recorded_at FROM shift_check_history
                         WHERE shift_no=? ORDER BY sequence DESC LIMIT ?""",
                      (shift_no, limit)).fetchall()
    current = db.execute("SELECT lamps FROM shift_check WHERE shift_no=?", (shift_no,)).fetchone()
    return {"shift": shift_no, "current_lamps": None if current is None else current["lamps"],
            "entries": [dict(row) for row in rows]}


def _registered_shifts(db):
    return [dict(row) for row in db.execute(
        "SELECT shift_no,lamps FROM shift_check ORDER BY shift_no")]


def check_ledger(db, data):
    fields(data, (), ("limit",))
    limit = integer(data.get("limit", SCROLL_SIZE), 1, 100)
    rows = db.execute("""SELECT shift_no,lamps,original_received,updated_at FROM shift_check
                         ORDER BY shift_no LIMIT ?""", (limit,)).fetchall()
    shifts = [dict(row) | {"original_received": bool(row["original_received"])} for row in rows]
    return {"shifts": shifts, "count": len(shifts)}


# ---------------------------------------------------------------- 交班卷

def _active_scroll_id(db):
    row = db.execute("SELECT value FROM handover_state WHERE name='active_scroll'").fetchone()
    return None if row is None or row["value"] is None else row["value"]


def _load_scroll(db, scroll_id):
    row = db.execute("SELECT * FROM handover_scroll WHERE id=?", (key(scroll_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "scroll_unknown", "Handover scroll is unavailable")
    return dict(row)


def _scroll_cells(scroll):
    cutoffs = json.loads(scroll["cutoffs"])
    stored = json.loads(scroll["cells"])
    cells = []
    for index, (lo, hi) in enumerate(stored):
        cells.append({
            "cell": index + 1,
            "first_shift": scroll["first_shift"] + cutoffs[index],
            "last_shift": scroll["first_shift"] + cutoffs[index + 1] - 1,
            "min_lamps": lo, "max_lamps": hi, "extra": hi - lo,
        })
    return cutoffs, cells


def _scroll_summary(scroll, shifts):
    cutoffs, cells = _scroll_cells(scroll)
    values = [row["lamps"] for row in shifts]
    extra_for_one_less = minimum_extra_for_narrower(
        values, scroll["cell_count"], scroll["total_extra"], scroll["max_extra"])
    return {
        "scroll": scroll["id"], "first_shift": scroll["first_shift"],
        "shift_count": len(shifts), "cell_count": scroll["cell_count"],
        "cells": cells, "total_extra": scroll["total_extra"],
        "max_extra": scroll["max_extra"], "active": bool(scroll["active"]),
        "cutoffs": [scroll["first_shift"] + offset for offset in cutoffs[1:-1]],
        "narrow_by_one": {"possible": extra_for_one_less is not None,
                          "additional_total_extra": extra_for_one_less},
    }


def cut_handover_scroll(db, data):
    fields(data, ("scroll",), ("cells", "activate"))
    scroll_id = key(data["scroll"])
    cell_count = integer(data.get("cells", DEFAULT_CELLS), 1)
    activate = bool(data.get("activate", True))
    if db.execute("SELECT 1 FROM handover_scroll WHERE id=?", (scroll_id,)).fetchone():
        raise ServiceError(409, "scroll_exists", "Scroll identifier has already been cut")
    shifts = _registered_shifts(db)
    if not shifts:
        raise ServiceError(422, "ledger_empty", "Record at least one checked shift before cutting a scroll")
    shift_numbers = [row["shift_no"] for row in shifts]
    expected = list(range(shift_numbers[0], shift_numbers[0] + len(shift_numbers)))
    if shift_numbers != expected:
        raise ServiceError(422, "ledger_gap", "Every shift in the scroll must have a check on record")
    if cell_count > len(shifts):
        raise ServiceError(422, "cell_count_too_large", "A scroll cannot have more cells than shifts")
    values = [row["lamps"] for row in shifts]
    starts, cells, total, widest = choose_partition(values, cell_count)
    cutoffs = starts + [len(values)]
    db.execute("""INSERT INTO handover_scroll
                  (id,first_shift,cell_count,total_extra,max_extra,active,cutoffs,cells)
                  VALUES(?,?,?,?,?,0,?,?)""",
               (scroll_id, shift_numbers[0], cell_count, total, widest,
                encode(cutoffs), encode(cells)))
    if activate:
        _activate(db, scroll_id)
    return _scroll_summary(_load_scroll(db, scroll_id), shifts)


def _activate(db, scroll_id):
    db.execute("UPDATE handover_scroll SET active=0 WHERE active=1")
    db.execute("UPDATE handover_scroll SET active=1 WHERE id=?", (scroll_id,))
    db.execute("""INSERT INTO handover_state(name,value) VALUES('active_scroll',?)
                  ON CONFLICT(name) DO UPDATE SET value=excluded.value""", (scroll_id,))


def activate_handover_scroll(db, data):
    fields(data, ("scroll",))
    scroll = _load_scroll(db, data["scroll"])
    _activate(db, scroll["id"])
    return _scroll_summary(_load_scroll(db, scroll["id"]), _registered_shifts(db))


def show_handover_scroll(db, data):
    fields(data, (), ("scroll",))
    scroll_id = data["scroll"] if data.get("scroll") else _active_scroll_id(db)
    if scroll_id is None:
        raise ServiceError(404, "scroll_unknown", "No active handover scroll")
    scroll = _load_scroll(db, scroll_id)
    return _scroll_summary(scroll, _registered_shifts(db))


def _cell_for_shift(scroll, shift_no):
    cutoffs = json.loads(scroll["cutoffs"])
    cells = json.loads(scroll["cells"])
    index = shift_no - scroll["first_shift"]
    if index < 0 or index >= cutoffs[-1]:
        return None
    cell_pos = bisect_right(cutoffs, index) - 1
    lo, hi = cells[cell_pos]
    return cell_pos, lo, hi


def read_handover_cell(db, data):
    fields(data, ("shift",), ("scroll",))
    shift_no = integer(data["shift"], 1)
    scroll_id = data["scroll"] if data.get("scroll") else _active_scroll_id(db)
    if scroll_id is None:
        raise ServiceError(404, "scroll_unknown", "No active handover scroll")
    scroll = _load_scroll(db, scroll_id)
    located = _cell_for_shift(scroll, shift_no)
    if located is None:
        raise ServiceError(404, "shift_outside_scroll", "Shift is not covered by this scroll")
    cell_pos, lo, hi = located
    return {"scroll": scroll["id"], "shift": shift_no, "cell": cell_pos + 1,
            "min_lamps": lo, "max_lamps": hi, "extra": hi - lo}


# ---------------------------------------------------------------- 查灯申请

def _decide_from_sheet(cell_lo, cell_hi, threshold):
    if cell_lo >= threshold:
        return "dispatched"
    if cell_hi < threshold:
        return "closed"
    return "waiting"


def submit_lamp_request(db, data):
    fields(data, ("request", "shift", "threshold"))
    request_id = key(data["request"])
    shift_no = integer(data["shift"], 1)
    threshold = integer(data["threshold"], 0)
    if db.execute("SELECT 1 FROM lamp_requests WHERE id=?", (request_id,)).fetchone():
        raise ServiceError(409, "request_exists", "Application identifier is already in use")
    original = db.execute(
        "SELECT lamps,original_received FROM shift_check WHERE shift_no=?",
        (shift_no,)).fetchone()
    record = {"id": request_id, "shift_no": shift_no, "threshold": threshold,
              "scroll_id": None, "cell_index": None, "cell_min": None, "cell_max": None}
    if original is not None and original["original_received"]:
        # 原单实数优先，哪怕纸上已经给过准话。
        record.update(status="dispatched" if original["lamps"] >= threshold else "closed",
                      decided_by="original")
    else:
        scroll_id = _active_scroll_id(db)
        if scroll_id is None:
            raise ServiceError(422, "no_basis", "Neither an original check nor an active scroll is available")
        scroll = _load_scroll(db, scroll_id)
        located = _cell_for_shift(scroll, shift_no)
        if located is None:
            raise ServiceError(404, "shift_outside_scroll", "Shift is not covered by the active scroll")
        cell_pos, lo, hi = located
        record.update(status=_decide_from_sheet(lo, hi, threshold), decided_by="sheet",
                      scroll_id=scroll_id, cell_index=cell_pos + 1, cell_min=lo, cell_max=hi)
    db.execute("""INSERT INTO lamp_requests
                  (id,shift_no,threshold,status,decided_by,scroll_id,cell_index,cell_min,cell_max,
                   dispatched)
                  VALUES(:id,:shift_no,:threshold,:status,:decided_by,:scroll_id,:cell_index,
                         :cell_min,:cell_max,:dispatched)""",
               record | {"dispatched": 1 if record["status"] == "dispatched" else 0})
    return _request_payload(db, db.execute(
        "SELECT * FROM lamp_requests WHERE id=?", (request_id,)).fetchone())


def _request_payload(db, row):
    row = dict(row)
    # 即使原单后来改判，受理时据哪一格作答的履历仍随申请保留。
    basis = None
    if row["scroll_id"] is not None:
        basis = {"scroll": row["scroll_id"], "cell": row["cell_index"],
                 "min_lamps": row["cell_min"], "max_lamps": row["cell_max"]}
    payload = {"request": row["id"], "shift": row["shift_no"], "threshold": row["threshold"],
               "status": row["status"], "decided_by": row["decided_by"], "sheet_basis": basis,
               "dispatched": bool(row["dispatched"]), "empty_run": bool(row["empty_run"]),
               "updated_at": row["updated_at"]}
    payload["should_dispatch_now"] = _current_duty(db, row)
    return payload


def _current_duty(db, row):
    """现在该不该出勤：原单到位按实数；否则按当前交班纸的格给确定准话，拿不准为否。"""
    original = db.execute(
        "SELECT lamps,original_received FROM shift_check WHERE shift_no=?",
        (row["shift_no"],)).fetchone()
    if original is not None and original["original_received"]:
        return original["lamps"] >= row["threshold"]
    scroll_id = _active_scroll_id(db)
    if scroll_id is None:
        return False
    scroll = _load_scroll(db, scroll_id)
    located = _cell_for_shift(scroll, row["shift_no"])
    if located is None:
        return False
    return _decide_from_sheet(located[1], located[2], row["threshold"]) == "dispatched"

def _revalidate_waiting(db, shift_no, lamps):
    rows = db.execute(
        "SELECT * FROM lamp_requests WHERE shift_no=? AND decided_by='sheet'",
        (shift_no,)).fetchall()
    for row in rows:
        # 原单实数优先，哪怕纸上已经给了派出或结案的准话。
        status = "dispatched" if lamps >= row["threshold"] else "closed"
        db.execute("""UPDATE lamp_requests SET status=?,decided_by='original',
                      dispatched=CASE WHEN ?='dispatched' THEN 1 ELSE dispatched END,
                      updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                   (status, status, row["id"]))


def _recompute_empty_runs(db, shift_no, lamps):
    # 纸上已派出（留有格次依据）、经原单核对没到起查根数的申请列入空跑；
    # 已出勤工时由 dispatched 标记照记，空跑只记录白跑的那部分。
    rows = db.execute("""SELECT * FROM lamp_requests WHERE shift_no=? AND dispatched=1
                         AND scroll_id IS NOT NULL""", (shift_no,)).fetchall()
    for row in rows:
        db.execute("UPDATE lamp_requests SET empty_run=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (1 if lamps < row["threshold"] else 0, row["id"]))


def receive_original_sheet(db, data):
    """迟到原单：以实数为准，重判留窗申请并登记空跑。"""
    fields(data, ("shift", "lamps"))
    shift_no = integer(data["shift"], 1)
    lamps = integer(data["lamps"], 0)
    existing = db.execute(
        "SELECT lamps FROM shift_check WHERE shift_no=?", (shift_no,)).fetchone()
    changed = existing is None or existing["lamps"] != lamps
    db.execute("""INSERT INTO shift_check(shift_no,lamps,original_received) VALUES(?,?,1)
                  ON CONFLICT(shift_no) DO UPDATE SET lamps=excluded.lamps,
                      original_received=1, updated_at=CURRENT_TIMESTAMP""",
               (shift_no, lamps))
    db.execute("INSERT INTO shift_check_history(shift_no,lamps,kind) VALUES(?,?,?)",
               (shift_no, lamps, "correction"))
    result = {"shift": shift_no, "lamps": lamps, "changed": changed, "deduped": False}
    _revalidate_waiting(db, shift_no, lamps)
    _recompute_empty_runs(db, shift_no, lamps)
    affected = db.execute("""SELECT id,status,empty_run FROM lamp_requests WHERE shift_no=?
                             ORDER BY created_at,id""", (shift_no,)).fetchall()
    return result | {"requests": [dict(row) for row in affected]}


def inspect_lamp_request(db, data):
    fields(data, ("request",))
    row = db.execute("SELECT * FROM lamp_requests WHERE id=?", (key(data["request"]),)).fetchone()
    if row is None:
        raise ServiceError(404, "request_unknown", "Lamp request is unavailable")
    payload = _request_payload(db, row)
    scroll_id = _active_scroll_id(db)
    if scroll_id is not None:
        scroll = _load_scroll(db, scroll_id)
        located = _cell_for_shift(scroll, row["shift_no"])
        if located is not None:
            payload["current_sheet_basis"] = {
                "scroll": scroll_id, "cell": located[0] + 1,
                "min_lamps": located[1], "max_lamps": located[2]}
    return payload


def empty_run_ledger(db, data):
    fields(data, (), ("scroll",))
    scroll_id = data.get("scroll") or _active_scroll_id(db)
    if scroll_id is None:
        raise ServiceError(404, "scroll_unknown", "No active handover scroll")
    scroll = _load_scroll(db, scroll_id)
    rows = db.execute("""SELECT id,shift_no,threshold,cell_index,cell_min,cell_max
                         FROM lamp_requests WHERE empty_run=1 ORDER BY shift_no,id""").fetchall()
    dispatched_hours = db.execute(
        "SELECT count(*) AS total FROM lamp_requests WHERE dispatched=1").fetchone()["total"]
    return {"scroll": scroll["id"], "empty_runs": [
        {"request": row["id"], "shift": row["shift_no"], "threshold": row["threshold"],
         "decided_cell": row["cell_index"], "cell_min": row["cell_min"], "cell_max": row["cell_max"]}
        for row in rows], "empty_run_count": len(rows), "dispatched_hours": dispatched_hours}
