"""按岗位呈现转运工作清单、床旁代号与接收事实。"""

from ..contract import STAGES, deny, identifier, integer, missing, obj, selection
from ..credentials import registry
from ..transfers import dispatch, orders
from . import receipts


def can_oversee(cx, now, who, trip):
    if who.role == "planner" and who.employer == trip["sender"]:
        return True
    if who.role == "dispatcher" and who.employer == trip["carrier"]:
        return True
    if who.role == "auditor" and who.employer in orders.participant_orgs(trip):
        return True
    if who.role == "ward" and who.employer == trip["sender"]:
        if not registry.facility_uses_wards(cx, who.employer):
            return True
        if trip["current_ward"] in set(registry.duty_wards(cx, who.worker, now)):
            return True
        # 病区只能回看自己实际完成的历史。
        return cx.execute(
            """SELECT 1 FROM ward_move_receipts WHERE trip=?
               AND (first_worker=? OR second_worker=?) LIMIT 1""",
            (trip["code"], who.worker, who.worker),
        ).fetchone() is not None
    return False


def allocated(cx, who, trip):
    if trip["current_plan"] is None:
        return None
    current = dispatch.plan(cx, trip["current_plan"])
    if who.role not in {"driver", "escort"} or who.worker != current[who.role] or who.employer != trip["carrier"]:
        return None
    return current


def can_receive(who, trip):
    return who.role == "receiver" and who.employer == trip["destination"] and who.worker == trip["receiver"]


def plan_visible(who, trip, plan):
    if plan is None:
        return False
    return ((who.role in {"ward", "planner"} and who.employer == trip["sender"])
            or (who.role in {"dispatcher", "auditor", "driver", "escort"} and who.employer == trip["carrier"]))


def trip_projection(cx, now, who, trip):
    crew = allocated(cx, who, trip)
    if not (can_oversee(cx, now, who, trip) or crew or can_receive(who, trip)):
        missing()
    result = orders.summary(trip)
    if can_receive(who, trip) and not can_oversee(cx, now, who, trip):
        result.pop("sender")
        result.pop("equipment")
    duty_wards = set(registry.duty_wards(cx, who.worker, now)) if who.role == "ward" else set()
    alias_allowed = (
        (who.role == "planner" and who.employer == trip["sender"])
        or (who.role == "ward" and who.employer == trip["sender"]
            and (not registry.facility_uses_wards(cx, who.employer)
                 or trip["current_ward"] in duty_wards
                 or cx.execute(
                     "SELECT 1 FROM ward_move_receipts WHERE trip=? AND (first_worker=? OR second_worker=?) LIMIT 1",
                     (trip["code"], who.worker, who.worker),
                 ).fetchone() is not None))
        or (crew and who.role == "escort" and trip["stage"] in {"ready", "in_care", "delivered"})
        or (can_receive(who, trip) and trip["stage"] in {"in_care", "delivered"})
    )
    if alias_allowed:
        result["patient_alias"] = trip["patient_alias"]
    if can_oversee(cx, now, who, trip) or can_receive(who, trip):
        result["receiver"] = trip["receiver"]
    if who.employer == trip["sender"] and who.role in {"planner", "ward", "auditor"} and trip["current_ward"]:
        result["current_ward"] = trip["current_ward"]
    if trip["suspended"] and not can_receive(who, trip):
        result["hold_reason"] = trip["suspend_reason"]
    current = dispatch.plan(cx, trip["current_plan"]) if trip["current_plan"] else None
    if plan_visible(who, trip, current):
        result["plan"] = {
            key: current[key] for key in ("code", "driver", "escort", "vehicle", "closed_at", "close_reason")
        }
        if current["closed_at"] is None:
            result["plan"]["confirmed_roles"] = sorted(
                "driver" if item["worker"] == current["driver"] else "escort"
                for item in dispatch.stable_acknowledgments(cx, now, current)
            )
    if who.employer == trip["sender"] and who.role in {"planner", "ward", "auditor"}:
        open_move = cx.execute(
            "SELECT code,from_ward,to_ward,expires_at FROM ward_moves WHERE trip=? AND state='open' LIMIT 1",
            (trip["code"],),
        ).fetchone()
        if open_move is not None:
            result["open_ward_move"] = dict(open_move)
    return result


def inspect_trip(cx, now, who, data):
    obj(data, required=("trip",))
    return trip_projection(cx, now, who, orders.fetch(cx, data["trip"]))


def work_conditions(cx, now, who):
    key = who.employer
    if who.role in {"planner"}:
        return "t.sender=?", (key,)
    if who.role == "ward":
        if not registry.facility_uses_wards(cx, key):
            return "t.sender=?", (key,)
        duty = registry.duty_wards(cx, who.worker, now)
        if not duty:
            return (
                """EXISTS (SELECT 1 FROM ward_move_receipts m WHERE m.trip=t.code
                          AND (m.first_worker=? OR m.second_worker=?))""",
                (who.worker, who.worker),
            )
        marks = ",".join("?" for _ in duty)
        return (
            f"""(t.current_ward IN ({marks}) OR EXISTS (
                    SELECT 1 FROM ward_move_receipts m WHERE m.trip=t.code
                      AND (m.first_worker=? OR m.second_worker=?)))""",
            (*duty, who.worker, who.worker),
        )
    if who.role == "dispatcher":
        return "t.carrier=?", (key,)
    if who.role == "auditor":
        return "(t.sender=? OR t.carrier=? OR t.destination=?)", (key, key, key)
    if who.role == "receiver":
        return "t.destination=? AND t.receiver=?", (key, who.worker)
    if who.role in {"driver", "escort"}:
        return f"t.carrier=? AND p.{who.role}=?", (key, who.worker)
    deny()


def list_trips(cx, now, who, data):
    obj(data, optional=("stage", "after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    clause, args = work_conditions(cx, now, who)
    fields = [*args, after]
    extra = ""
    if "stage" in data:
        extra = "AND t.stage=?"
        fields.append(selection(data["stage"], STAGES, "办理状态"))
    rows = cx.execute(
        f"""SELECT t.* FROM trips t LEFT JOIN plans p ON t.current_plan=p.code
            WHERE ({clause}) AND t.code>? {extra} ORDER BY t.code LIMIT ?""",
        (*fields, limit + 1),
    ).fetchall()
    items = [trip_projection(cx, now, who, row) for row in rows[:limit]]
    return {"items": items, "next_after": items[-1]["trip"] if len(rows) > limit else None}


def list_receipts(cx, now, who, data):
    obj(data, required=("trip",), optional=("after", "limit"))
    trip = orders.fetch(cx, data["trip"])
    result = receipts.visible(cx, who, trip, data.get("after", 0), data.get("limit", 30))
    if not (result["items"] or can_oversee(cx, now, who, trip) or allocated(cx, who, trip)
            or can_receive(who, trip)):
        missing()
    return result


def pending(cx, now, who, data):
    obj(data, optional=("after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=80)
    after = identifier(data["after"], "游标") if "after" in data else ""
    rows = cx.execute(
        """SELECT code,trip,plan,stage,starter,counterpart,started_at,expires_at
           FROM ceremonies WHERE code>? AND state='open' AND expires_at>?
             AND (starter=? OR counterpart=?) ORDER BY code LIMIT ?""",
        (after, now, who.worker, who.worker, limit + 1),
    ).fetchall()
    result = [dict(row) for row in rows[:limit]]
    return {"items": result, "next_after": result[-1]["code"] if len(rows) > limit else None}


def view_audit(cx, now, who, data):
    from .ledger import scoped_events
    return scoped_events(cx, who, data)
