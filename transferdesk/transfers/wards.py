"""医院内部病区的当班身份、院内移床与病区视角的可见范围。"""

from ..contract import (
    clash, deny, identifier, integer, missing, obj, patient_handle,
)
from ..credentials import proof, registry
from ..evidence import ledger
from . import orders

MOVE_TTL = 180


# ---------------------------------------------------------------- 名册与当班

def planner_of(identity, facility):
    if identity.role != "planner" or identity.employer != facility:
        deny("只有本医院预约人能管理病区当班")


def start_duty(cx, now, identity, data):
    obj(data, required=("ward", "worker", "duty"))
    ward = registry.find_ward(cx, data["ward"])
    planner_of(identity, ward["facility"])
    person = registry.worker_at(cx, identifier(data["worker"], "经办人"), now)
    if not registry.active_worker(person) or person["role"] != "ward" or person["employer"] != ward["facility"]:
        deny("当班经办人须是本医院在岗的病区交接岗位")
    if registry.current_certificate(cx, "worker", person["code"], now) is None:
        clash("worker_unqualified", "经办人当前没有有效资格，不能安排当班")
    code = identifier(data["duty"], "当班编号")
    old = cx.execute(
        "SELECT * FROM ward_duties WHERE worker=? AND ended_at IS NULL", (person["code"],),
    ).fetchone()
    if old is not None and old["ward"] == ward["code"]:
        return {"duty": old["code"], "ward": ward["code"], "worker": person["code"], "unchanged": True}
    if cx.execute("SELECT 1 FROM ward_duties WHERE code=?", (code,)).fetchone():
        clash("duty_exists", "当班编号已使用")
    if old is not None:
        cx.execute("UPDATE ward_duties SET ended_at=? WHERE code=?", (now, old["code"]))
        ledger.append(cx, now, "ward_duty_closed", identity.worker, old["code"],
                      audience=(ward["facility"],), facts={"ward": old["ward"], "worker": person["code"]})
    cx.execute(
        "INSERT INTO ward_duties(code,ward,worker,started_at) VALUES(?,?,?,?)",
        (code, ward["code"], person["code"], now),
    )
    ledger.append(cx, now, "ward_duty_started", identity.worker, code, audience=(ward["facility"],),
                  facts={"ward": ward["code"], "worker": person["code"]})
    return {"duty": code, "ward": ward["code"], "worker": person["code"], "started_at": now}


def end_duty(cx, now, identity, data):
    obj(data, required=("duty",))
    row = cx.execute("SELECT * FROM ward_duties WHERE code=?", (identifier(data["duty"], "当班编号"),)).fetchone()
    if row is None:
        missing()
    ward = registry.find_ward(cx, row["ward"])
    planner_of(identity, ward["facility"])
    if row["ended_at"] is None:
        cx.execute("UPDATE ward_duties SET ended_at=? WHERE code=?", (now, row["code"]))
        ledger.append(cx, now, "ward_duty_closed", identity.worker, row["code"], audience=(ward["facility"],),
                      facts={"ward": row["ward"], "worker": row["worker"]})
    return {"duty": row["code"], "ward": row["ward"], "ended_at": row["ended_at"] or now}


# ------------------------------------------------ 预约关联到当前责任病区

def link_trip(cx, now, identity, data):
    obj(data, required=("trip", "version", "ward"))
    trip = orders.fetch(cx, data["trip"])
    orders.requester(identity, trip)
    orders.has_version(trip, data["version"])
    orders.writable_plan(trip)
    ward = registry.ward_of_facility(cx, data["ward"], trip["sender"])
    if trip["current_ward"] == ward["code"]:
        return {"trip": trip["code"], "ward": ward["code"], "version": trip["version"], "unchanged": True}
    if trip["current_ward"] is not None:
        clash("ward_linked", "本病区关联只能通过院内移床变更")
    cx.execute("UPDATE trips SET current_ward=?,changed_at=? WHERE code=?",
               (ward["code"], now, trip["code"]))
    ledger.append(cx, now, "trip_ward_linked", identity.worker, trip["code"], trip=trip["code"],
                  audience=(trip["sender"],), facts={"ward": ward["code"]})
    return {"trip": trip["code"], "ward": ward["code"], "version": trip["version"]}


def require_linked(cx, trip):
    if not registry.facility_uses_wards(cx, trip["sender"]):
        return None
    if trip["current_ward"] is None:
        clash("ward_unlinked", "预约人尚未把本转运关联到当前病区")
    return registry.find_ward(cx, trip["current_ward"])


def require_pickup_authority(cx, now, identity, trip):
    """起运只能由当前责任病区的当班经办人发起。"""
    if identity.role != "ward" or identity.employer != trip["sender"]:
        deny("起运交接须由出发机构病区经办人发起")
    if not registry.facility_uses_wards(cx, trip["sender"]):
        return None
    ward = require_linked(cx, trip)
    if not registry.on_duty(cx, identity.worker, ward["code"], now):
        deny("只有当前责任病区的当班经办人能发起起运")
    return ward


# ------------------------------------------------------------- 院内移床

def movable(trip):
    if trip["stage"] not in {"requested", "assigned", "ready"}:
        clash("care_boundary_fixed", "起运已经完成，移床不再改变本行程")


def move_load(cx, code):
    row = cx.execute("SELECT * FROM ward_moves WHERE code=?", (identifier(code, "移床编号"),)).fetchone()
    if row is None:
        missing()
    return row


def open_move(cx, now, identity, data):
    obj(data, required=("trip", "version", "move", "to_ward", "patient_alias"))
    trip = orders.fetch(cx, data["trip"])
    orders.has_version(trip, data["version"])
    movable(trip)
    if identity.role != "ward" or identity.employer != trip["sender"]:
        deny("院内移床须由原病区经办人发起")
    if not registry.facility_uses_wards(cx, trip["sender"]):
        deny("本医院没有内部病区配置，不能办理院内移床")
    origin = require_linked(cx, trip)
    if not registry.on_duty(cx, identity.worker, origin["code"], now):
        deny("只有原病区的当班经办人能发起移床")
    target = registry.ward_of_facility(cx, data["to_ward"], trip["sender"])
    if target["code"] == origin["code"]:
        clash("same_ward", "接收病区须与原病区不同")
    if trip["patient_alias"] != patient_handle(data["patient_alias"]):
        clash("alias_mismatch", "患者代号与交接对象不符")
    code = identifier(data["move"], "移床编号")
    if cx.execute("SELECT 1 FROM ward_moves WHERE code=?", (code,)).fetchone():
        clash("move_exists", "此移床编号已使用")
    earlier = cx.execute("SELECT * FROM ward_moves WHERE trip=? AND state='open'", (trip["code"],)).fetchone()
    if earlier:
        if earlier["expires_at"] > now:
            clash("move_in_progress", "本转运有进行中的移床")
        cx.execute("UPDATE ward_moves SET state='void',changed_at=?,reason='expired' WHERE code=?",
                   (now, earlier["code"]))
    receiver = cx.execute(
        """SELECT w.code FROM workers w JOIN ward_duties d ON d.worker=w.code
           WHERE d.ward=? AND d.started_at<=? AND d.ended_at IS NULL
             AND w.enabled=1 AND w.employer=? LIMIT 1""",
        (target["code"], now, trip["sender"]),
    ).fetchone()
    if receiver is None:
        clash("receiving_ward_unstaffed", "接收病区当前没有当班经办人")
    certificate = registry.held_certificate(cx, "worker", identity.certificate, identity.worker, now)
    badge = proof.credential_state(cx, now, identity.badge)
    expiry = min(now + MOVE_TTL, certificate["finish"], badge["valid_until"])
    cx.execute(
        """INSERT INTO ward_moves(code,trip,trip_version,from_ward,to_ward,starter,starter_badge,
                          starter_certificate,starter_epoch,patient_alias,receiver,started_at,expires_at,
                          state,changed_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
        (code, trip["code"], trip["version"], origin["code"], target["code"], identity.worker, identity.badge,
         identity.certificate, identity.credential_epoch, trip["patient_alias"], receiver["code"], now, expiry, now),
    )
    ledger.append(cx, now, "ward_move_opened", identity.worker, code, trip=trip["code"],
                  audience=(trip["sender"],),
                  facts={"from_ward": origin["code"], "to_ward": target["code"], "expires_at": expiry})
    return {"move": code, "trip": trip["code"], "from_ward": origin["code"], "to_ward": target["code"],
            "expires_at": expiry}


def confirm_move(cx, now, identity, data):
    obj(data, required=("move", "patient_alias"))
    move = move_load(cx, data["move"])
    trip = orders.fetch(cx, move["trip"])
    if move["state"] != "open":
        clash("move_ended", "移床已完成或作废")
    if not move["started_at"] <= now < move["expires_at"]:
        clash("move_expired", "移床已超过签认期限")
    if identity.worker == move["starter"] or identity.employer != trip["sender"] or identity.role != "ward":
        deny("只能由接收病区的当班经办人确认移床")
    if not registry.on_duty(cx, identity.worker, move["to_ward"], now):
        deny("接收人须是接收病区的当班经办人")
    if trip["patient_alias"] != patient_handle(data["patient_alias"]) or data["patient_alias"] != move["patient_alias"]:
        clash("alias_mismatch", "现场患者代号与移床对象不符")
    movable(trip)
    orders.has_version(trip, move["trip_version"])
    live = proof.stamp_live(cx, now, move["starter_badge"], move["starter"],
                            move["starter_epoch"], move["starter_certificate"])
    if not live:
        clash("starter_proof_changed", "发起时使用的身份凭据已经无效")
    receipt = cx.execute(
        """INSERT INTO ward_move_receipts(move,trip,from_ward,to_ward,first_worker,first_badge,
                  first_certificate,second_worker,second_badge,second_certificate,patient_alias,
                  old_version,new_version,transferred_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (move["code"], trip["code"], move["from_ward"], move["to_ward"], move["starter"], move["starter_badge"],
         move["starter_certificate"], identity.worker, identity.badge, identity.certificate,
         trip["patient_alias"], trip["version"], trip["version"] + 1, now),
    ).fetchone()
    cx.execute(
        "UPDATE trips SET current_ward=?,version=version+1,changed_at=? WHERE code=? AND version=?",
        (move["to_ward"], now, trip["code"], trip["version"]),
    )
    cx.execute("UPDATE ward_moves SET state='completed',changed_at=? WHERE code=?", (now, move["code"]))
    # 旧病区尚未完成的起运签认不能再把患者放给车队。
    cx.execute(
        "UPDATE ceremonies SET state='void',changed_at=?,reason='ward_moved' WHERE trip=? AND state='open'",
        (now, trip["code"]),
    )
    ledger.append(cx, now, "ward_move_confirmed", identity.worker, move["code"], trip=trip["code"],
                  audience=(trip["sender"],),
                  facts={"from_ward": move["from_ward"], "to_ward": move["to_ward"], "receipt": receipt["seq"]})
    return render_receipt(receipt)


def abort_move(cx, now, identity, data):
    obj(data, required=("move",))
    move = move_load(cx, data["move"])
    if move["starter"] != identity.worker:
        deny()
    if move["state"] == "open":
        cx.execute("UPDATE ward_moves SET state='void',changed_at=?,reason='aborted' WHERE code=?",
                   (now, move["code"]))
        ledger.append(cx, now, "ward_move_aborted", identity.worker, move["code"], trip=move["trip"],
                      audience=(identity.employer,))
    return {"move": move["code"], "state": "void"}


# --------------------------------------------------------------- 病区视角

def render_receipt(row):
    return {key: row[key] for key in (
        "seq", "move", "trip", "from_ward", "to_ward", "first_worker", "second_worker",
        "patient_alias", "old_version", "new_version", "transferred_at",
    )}


def can_see_move(cx, now, who, row):
    if who.employer != registry.find_ward(cx, row["to_ward"])["facility"]:
        return False
    if who.role == "planner" or who.role == "auditor":
        return True
    if who.role != "ward":
        return False
    if row["first_worker"] == who.worker or row["second_worker"] == who.worker:
        return True
    wards = set(registry.duty_wards(cx, who.worker, now))
    return row["from_ward"] in wards or row["to_ward"] in wards


def list_move_receipts(cx, now, who, data):
    obj(data, required=("trip",), optional=("after", "limit"))
    trip = orders.fetch(cx, data["trip"])
    if who.employer != trip["sender"] or who.role not in {"planner", "auditor", "ward"}:
        deny("只有本医院的预约人、审计员或病区能查看院内移床记录")
    after = integer(data.get("after", 0), "游标", high=2**63 - 1)
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    rows = cx.execute(
        "SELECT * FROM ward_move_receipts WHERE trip=? AND seq>? ORDER BY seq LIMIT ?",
        (trip["code"], after, limit + 1),
    ).fetchall()
    items = [render_receipt(row) for row in rows[:limit] if can_see_move(cx, now, who, row)]
    return {"items": items, "next_after": rows[limit - 1]["seq"] if len(rows) > limit else None}


def pending_moves(cx, now, who, data):
    """待接收信息只暴露必要字段，不含患者代号和完整转运内容。"""
    obj(data, optional=("after", "limit"))
    if who.role not in {"ward", "planner", "auditor"}:
        deny()
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    if who.role == "ward":
        wards = registry.duty_wards(cx, who.worker, now)
        if not wards:
            return {"items": [], "next_after": None}
        placeholders = ",".join("?" for _ in wards)
        rows = cx.execute(
            f"""SELECT m.code,m.trip,m.from_ward,m.to_ward,m.starter,m.receiver,m.started_at,m.expires_at
                FROM ward_moves m
                WHERE m.code>? AND m.state='open' AND m.expires_at>?
                  AND (m.to_ward IN ({placeholders}) OR m.starter=?)
                ORDER BY m.code LIMIT ?""",
            (after, now, *wards, who.worker, limit + 1),
        ).fetchall()
    else:
        rows = cx.execute(
            """SELECT m.code,m.trip,m.from_ward,m.to_ward,m.starter,m.receiver,m.started_at,m.expires_at
               FROM ward_moves m JOIN trips t ON t.code=m.trip
               WHERE m.code>? AND m.state='open' AND m.expires_at>? AND t.sender=?
               ORDER BY m.code LIMIT ?""",
            (after, now, who.employer, limit + 1),
        ).fetchall()
    items = [dict(row) for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["code"] if len(rows) > limit else None}
