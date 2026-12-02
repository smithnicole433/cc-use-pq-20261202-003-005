"""验证病区当班、院内移床、起运竞争边界与病区可见范围。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from transferdesk.contract import Fault
from support import EPOCH, OTHER, PATIENT, Scenario


class WardScenario(Scenario):
    def setUp(self):
        super().setUp()
        self.gateway.import_roster(self.ward_roster())
        for code in ("wh-planner", "wh-auditor", "nurse-a", "nurse-a2", "nurse-b",
                     "plain-ward", "plain-planner"):
            self.badges[code] = self.badge(code)

    def duty(self, ward, worker, duty_code, planner="wh-planner"):
        return self.act(planner, "start-duty", {"ward": ward, "worker": worker, "duty": duty_code})

    def ward_trip(self, code="ward-trip", **options):
        options.setdefault("ward", "ward-one")
        doc = self.trip_document(code, **options)
        return self.act("wh-planner", "request-trip", doc)

    def move_open(self, who, version, to_ward="ward-two", name="move-1", trip="ward-trip", alias=PATIENT):
        return self.act(who, "open-ward-move", {
            "trip": trip, "version": version, "move": name, "to_ward": to_ward, "patient_alias": alias,
        })

    def move_confirm(self, who, name="move-1", alias=PATIENT):
        return self.act(who, "confirm-ward-move", {"move": name, "patient_alias": alias})

    _duties = False

    def prepare_trip(self, code="ward-trip", plan="plan-ward", ward="ward-one", nurse="nurse-a", **options):
        created = self.ward_trip(code, ward=ward, **options)
        if not self._duties:
            self.duty("ward-one", nurse, "duty-shift-a")
            self.duty("ward-two", "nurse-b", "duty-shift-b")
            self._duties = True
        assigned = self.assign(code, plan, created["version"])
        self.affirm("carrier-driver", code, plan)
        ready = self.affirm("carrier-escort", code, plan)
        return ready


class DutyAndLinking(WardScenario):
    def test_duty_handover_closes_prior_shift_and_enforces_single_open_duty(self):
        first = self.duty("ward-one", "nurse-a", "duty-a1")
        self.assertEqual(first["ward"], "ward-one")
        # 重复安排同一病区当班是幂等的。
        again = self.duty("ward-one", "nurse-a", "duty-a1")
        self.assertTrue(again.get("unchanged"))
        # 同一人员转到另一病区当班，原当班自动结束。
        moved = self.duty("ward-two", "nurse-a", "duty-a2")
        self.assertEqual(moved["ward"], "ward-two")
        audit = self.act("wh-auditor", "view-audit", {"limit": 80})
        actions = [event["action"] for event in audit["items"]]
        self.assertIn("ward_duty_closed", actions)
        self.fault("forbidden", self.act, "nurse-b", "start-duty",
                   {"ward": "ward-one", "worker": "nurse-a", "duty": "forbidden-duty"})
        # 只有本医院预约人能安排当班。
        self.fault("forbidden", self.act, "ward-planner", "start-duty",
                   {"ward": "ward-one", "worker": "nurse-a", "duty": "cross-hospital"})

    def test_planner_links_trip_to_ward_and_cannot_relink_without_move(self):
        created = self.ward_trip("link-trip")
        self.fault("not_found", self.act, "wh-planner", "link-ward",
                   {"trip": "link-trip", "version": created["version"], "ward": "missing-ward"})
        linked = self.act("wh-planner", "link-ward",
                          {"trip": "link-trip", "version": created["version"], "ward": "ward-one"})
        self.assertEqual(linked["ward"], "ward-one")
        self.fault("ward_linked", self.act, "wh-planner", "link-ward",
                   {"trip": "link-trip", "version": created["version"], "ward": "ward-two"})
        view = self.act("wh-planner", "view-trip", {"trip": "link-trip"})
        self.assertEqual(view["current_ward"], "ward-one")
        # 跨医院病区不能关联。
        second = self.ward_trip("link-trip-2")
        self.fault("forbidden", self.act, "plain-planner", "link-ward",
                   {"trip": "link-trip-2", "version": second["version"], "ward": "ward-one"})

    def test_pickup_requires_linked_ward_and_current_duty(self):
        ready = self.ward_trip("unlinked-trip", ward=None)
        self.assign("unlinked-trip", "plan-unlinked", ready["version"])
        self.affirm("carrier-driver", "unlinked-trip", "plan-unlinked")
        ready = self.affirm("carrier-escort", "unlinked-trip", "plan-unlinked")
        self.fault("ward_unlinked", self.open, "nurse-a", ready["version"], "pickup", "no-link",
                   trip="unlinked-trip")
        self.duty("ward-one", "nurse-a", "duty-unlinked")
        self.fault("ward_unlinked", self.open, "nurse-b", ready["version"], "pickup", "wrong-ward",
                   trip="unlinked-trip")
        linked = self.act("wh-planner", "link-ward",
                          {"trip": "unlinked-trip", "version": ready["version"], "ward": "ward-one"})
        # 已关联到甲区，乙区当班人仍不能发起。
        self.duty("ward-two", "nurse-b", "duty-unlinked-b")
        self.fault("forbidden", self.open, "nurse-b", linked["version"], "pickup", "wrong-ward-2",
                   trip="unlinked-trip")
        opened = self.open("nurse-a", linked["version"], "pickup", "linked-pickup", trip="unlinked-trip")
        self.assertEqual(opened["counterpart"], "carrier-escort")


class BedMoveFlow(WardScenario):
    def test_two_ward_duties_confirm_same_alias_and_freeze_receipt(self):
        ready = self.prepare_trip()
        self.move_open("nurse-a", ready["version"])
        inbox = self.act("nurse-b", "pending-ward-moves", {})
        item = inbox["items"][0]
        self.assertEqual(item["code"], "move-1")
        self.assertNotIn("patient_alias", item)
        # 原病区不能自签自认。
        self.fault("forbidden", self.move_confirm, "nurse-a")
        # 代号错误不能签认。
        self.fault("alias_mismatch", self.move_confirm, "nurse-b", alias=OTHER)
        # 非当班人不能签认。
        self.fault("forbidden", self.move_confirm, "nurse-a2")
        moved = self.move_confirm("nurse-b")
        self.assertEqual(moved["from_ward"], "ward-one")
        self.assertEqual(moved["to_ward"], "ward-two")
        self.assertEqual(moved["new_version"], ready["version"] + 1)
        view = self.act("wh-planner", "view-trip", {"trip": "ward-trip"})
        self.assertEqual(view["current_ward"], "ward-two")
        history = self.act("nurse-b", "list-move-receipts", {"trip": "ward-trip"})
        self.assertEqual(history["items"], [moved])

    def test_old_ward_pickup_is_voided_and_new_ward_starts_fresh_while_crew_acknowledgments_hold(self):
        ready = self.prepare_trip()
        stale = self.open("nurse-a", ready["version"], "pickup", "old-pickup", trip="ward-trip")
        self.move_open("nurse-a", ready["version"], name="move-hold")
        moved = self.move_confirm("nurse-b", "move-hold")
        # 旧仪式已作废，随车照护员无法再确认。
        self.fault("ceremony_ended", self.confirm, "carrier-escort", stale["ceremony"])
        # 旧病区当班人不能再发起起运。
        self.fault("forbidden", self.open, "nurse-a", moved["new_version"], "pickup", "old-ward-again",
                   trip="ward-trip")
        view = self.act("nurse-b", "view-trip", {"trip": "ward-trip"})
        # 原班组到岗确认仍然有效，岗位、窗口与装备均未变。
        self.assertEqual(view["plan"]["confirmed_roles"], ["driver", "escort"])
        self.assertEqual(view["stage"], "ready")
        fresh = self.open("nurse-b", moved["new_version"], "pickup", "new-pickup", trip="ward-trip")
        pickup = self.confirm("carrier-escort", fresh["ceremony"])
        self.assertEqual(pickup["to_employer"], "demo-carrier")
        # 起运后移床被固定照护边界拒绝。
        self.fault("care_boundary_fixed", self.move_open, "nurse-b", pickup["new_version"],
                   name="too-late")

    def test_move_abort_and_expiry_leave_trip_with_original_ward(self):
        ready = self.prepare_trip()
        opened = self.move_open("nurse-a", ready["version"], name="move-cancel")
        self.fault("forbidden", self.act, "nurse-b", "abort-ward-move", {"move": "move-cancel"})
        self.act("nurse-a", "abort-ward-move", {"move": "move-cancel"})
        self.fault("move_ended", self.move_confirm, "nurse-b", "move-cancel")
        view = self.act("wh-planner", "view-trip", {"trip": "ward-trip"})
        self.assertEqual(view["current_ward"], "ward-one")
        # 作废后可以重新发起。
        second = self.move_open("nurse-a", ready["version"], name="move-again")
        self.clock.advance(second["expires_at"] - self.clock())
        self.fault("move_expired", self.move_confirm, "nurse-b", "move-again")

    def test_receiving_ward_without_duty_cannot_be_target(self):
        ready = self.prepare_trip()
        self.act("wh-planner", "end-duty", {"duty": "duty-shift-b"})
        self.fault("receiving_ward_unstaffed", self.move_open, "nurse-a", ready["version"],
                   name="move-empty")


class WardRace(WardScenario):
    def _race_round(self, round_index, order):
        code = f"race-trip-{round_index}"
        ready = self.prepare_trip(code, f"plan-race-{round_index}")
        pickup_signed = self.signed("carrier-escort", "confirm-custody", {
            "ceremony": f"race-pickup-{round_index}", "patient_alias": PATIENT,
        }, f"pickup-req-{round_index}")
        move_signed = self.signed("nurse-b", "confirm-ward-move", {
            "move": f"race-move-{round_index}", "patient_alias": PATIENT,
        }, f"move-req-{round_index}")
        self.open("nurse-a", ready["version"], "pickup", f"race-pickup-{round_index}", trip=code)
        self.move_open("nurse-a", ready["version"], name=f"race-move-{round_index}", trip=code)

        def attempt(signed):
            try:
                self.gateway.command(signed)
                return "ok"
            except Fault:
                return "rejected"

        if order == "concurrent":
            barrier = Barrier(2)

            def run(signed):
                barrier.wait(timeout=5)
                return attempt(signed)

            with ThreadPoolExecutor(2) as workers:
                list(workers.map(run, (pickup_signed, move_signed)))
        else:
            # 控制提交顺序，验证两种结果都由同一事务边界裁定。
            first, second = (pickup_signed, move_signed) if order == "pickup-first" else (
                move_signed, pickup_signed)
            attempt(first)
            attempt(second)
        view = self.act("wh-planner", "view-trip", {"trip": code})
        if view["stage"] == "in_care":
            # 起运先完成：未完成移床被作废，行程不改变。
            self.assertNotIn("open_ward_move", view)
            outcome = "pickup_first"
        else:
            self.assertEqual(view["current_ward"], "ward-two")
            # 移床先完成：接收车队须取得新病区签认。
            self.fault("ceremony_ended", self.confirm, "carrier-escort",
                       f"race-pickup-{round_index}")
            fresh = self.open("nurse-b", view["version"], "pickup",
                              f"race-new-pickup-{round_index}", trip=code)
            self.confirm("carrier-escort", fresh["ceremony"])
            outcome = "move_first"
        # 送达以释放乘务组，供下一回合复用。
        current = self.act("carrier-escort", "view-trip", {"trip": code})
        arrived = self.open("carrier-escort", current["version"], "arrival",
                            f"race-arrival-{round_index}", trip=code)
        self.act("home-receiver", "confirm-custody",
                 {"ceremony": arrived["ceremony"], "patient_alias": PATIENT})
        return outcome

    def test_pickup_and_move_are_serialized_each_outcome_is_exclusive(self):
        self.clock.advance(1500)
        pickup_first = self._race_round(0, "pickup-first")
        self.assertEqual(pickup_first, "pickup_first")
        self.clock.advance(1500)
        move_first = self._race_round(1, "move-first")
        self.assertEqual(move_first, "move_first")
        # 真实并发下也只有一种动作能合法完成，结果必属二者之一。
        self.clock.advance(1500)
        concurrent_outcome = self._race_round(2, "concurrent")
        self.assertIn(concurrent_outcome, {"pickup_first", "move_first"})
        self.assertTrue(self.gateway.inspect()["ok"])


class NightShift(WardScenario):
    def test_night_handover_requires_new_duty_but_keeps_trip_and_plan(self):
        self.clock.advance(4000)
        ready = self.prepare_trip("night-trip", "plan-night")
        self.move_open("nurse-a", ready["version"], name="night-move", trip="night-trip")
        # 夜班交接：甲区原经办人下班，新经办人接管同一病区。
        self.act("wh-planner", "end-duty", {"duty": "duty-shift-a"})
        self.duty("ward-one", "nurse-a2", "duty-night-a2")
        # 已下班的原经办人发起的移床仍可由乙区完成（发起凭据仍有效，事实已冻结在仪式上）。
        moved = self.move_confirm("nurse-b", "night-move")
        self.assertEqual(moved["first_worker"], "nurse-a")
        # 原经办人已不在新病区当班，不能再操作。
        self.fault("forbidden", self.open, "nurse-a", moved["new_version"], "pickup",
                   "off-duty-open", trip="night-trip")
        # 乙区夜班未变，由其完成起运。
        opened = self.open("nurse-b", moved["new_version"], "pickup", "night-pickup",
                           trip="night-trip")
        pickup = self.confirm("carrier-escort", opened["ceremony"])
        self.assertEqual(pickup["stage"], "pickup")
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_badge_retirement_voids_open_move_without_losing_history(self):
        ready = self.prepare_trip("badge-trip", "plan-badge")
        self.move_open("nurse-a", ready["version"], name="badge-move", trip="badge-trip")
        result = self.gateway.retire_badge("badge-nurse-a")
        self.fault("move_ended", self.move_confirm, "nurse-b", "badge-move")
        # 乘务组不受病区设备影响，派遣与到岗确认保留。
        view = self.act("wh-planner", "view-trip", {"trip": "badge-trip"})
        self.assertEqual(view["stage"], "ready")
        self.assertEqual(view["plan"]["confirmed_roles"], ["driver", "escort"])
        self.assertEqual(result["affected_trips"], [])
        # 换新设备后原病区可重新发起移床。
        self.badges["nurse-a"] = self.badge("nurse-a", "replacement-nurse-a")
        again = self.move_open("nurse-a", view["version"], name="badge-move-again", trip="badge-trip")
        self.assertEqual(again["to_ward"], "ward-two")


class DispatchRetention(WardScenario):
    def test_crew_plan_and_acknowledgments_survive_move_and_amend_releases_move(self):
        ready = self.prepare_trip("retain-trip", "plan-retain")
        self.move_open("nurse-a", ready["version"], name="retain-move", trip="retain-trip")
        moved = self.move_confirm("nurse-b", "retain-move")
        view = self.act("wh-planner", "view-trip", {"trip": "retain-trip"})
        self.assertEqual(view["plan"]["code"], "plan-retain")
        self.assertEqual(view["plan"]["confirmed_roles"], ["driver", "escort"])
        # 预约改约会同时作废未完成移床并释放派遣。
        another = self.prepare_trip(
            "amend-trip", "plan-amend",
            window_start=EPOCH + 2000, window_end=EPOCH + 2600,
        )
        self.move_open("nurse-a", another["version"], name="amend-move", trip="amend-trip")
        amended = self.act("wh-planner", "amend-trip", {
            "trip": "amend-trip", "version": another["version"], "carrier": "demo-carrier",
            "receiver": "home-receiver", "window_start": EPOCH + 2000, "window_end": EPOCH + 2500,
            "equipment": ["stretcher"],
        })
        self.fault("move_ended", self.move_confirm, "nurse-b", "amend-move")
        self.assertEqual(amended["stage"], "requested")
        # 移床完成的行程不受改单影响，仍可由新病区起运。
        opened = self.open("nurse-b", moved["new_version"], "pickup", "retain-pickup",
                           trip="retain-trip")
        self.confirm("carrier-escort", opened["ceremony"])


class WardVisibility(WardScenario):
    def test_ward_sees_only_duty_ward_patients_and_own_completed_history(self):
        first = self.prepare_trip("visible-trip", "plan-visible")
        self.move_open("nurse-a", first["version"], name="visible-move", trip="visible-trip")
        moved = self.move_confirm("nurse-b", "visible-move")
        # 另一趟始终属于甲区，使用不重叠窗口以复用同一乘务组。
        self.prepare_trip("other-ward-trip", "plan-other",
                          window_start=EPOCH + 3000, window_end=EPOCH + 3600)
        work_a = self.act("nurse-a", "list-trips", {})
        codes = {item["trip"] for item in work_a["items"]}
        self.assertIn("visible-trip", codes)  # 自己实际完成过移床的历史
        self.assertIn("other-ward-trip", codes)  # 当前当班病区的在办
        self.open("nurse-b", moved["new_version"], "pickup", "visible-pickup", trip="visible-trip")
        self.confirm("carrier-escort", "visible-pickup")
        # 甲区交班后只剩自己完成的历史，看不到乙区在办。
        self.act("wh-planner", "end-duty", {"duty": "duty-shift-a"})
        self.act("wh-planner", "end-duty", {"duty": "duty-shift-b"})
        off_duty = self.act("nurse-a", "list-trips", {})
        off_codes = {item["trip"] for item in off_duty["items"]}
        self.assertEqual(off_codes, {"visible-trip"})
        history = self.act("nurse-a", "list-move-receipts", {"trip": "visible-trip"})
        self.assertEqual([item["seq"] for item in history["items"]], [moved["seq"]])
        # 乙区看不到甲区独有行程，直接查也被拒绝。
        self.fault("not_found", self.act, "nurse-b", "view-trip", {"trip": "other-ward-trip"})
        # 预约人仍可查整趟。
        planner = self.act("wh-planner", "list-trips", {})
        self.assertEqual({item["trip"] for item in planner["items"]},
                         {"visible-trip", "other-ward-trip"})
        # 病区代号暴露范围：乙区看不到甲区在办行程的代号。
        self.fault("not_found", self.act, "nurse-b", "view-trip", {"trip": "other-ward-trip"})

    def test_move_receipts_are_scoped_to_participating_wards(self):
        ready = self.prepare_trip("scoped-trip", "plan-scoped")
        self.move_open("nurse-a", ready["version"], name="scoped-move", trip="scoped-trip")
        moved = self.move_confirm("nurse-b", "scoped-move")
        self.assertEqual(self.act("nurse-a", "list-move-receipts", {"trip": "scoped-trip"})["items"],
                         [moved])
        self.assertEqual(self.act("nurse-b", "list-move-receipts", {"trip": "scoped-trip"})["items"],
                         [moved])
        self.fault("forbidden", self.act, "ward-assister", "list-move-receipts",
                   {"trip": "scoped-trip"})
        self.fault("forbidden", self.act, "carrier-desk", "list-move-receipts",
                   {"trip": "scoped-trip"})


class LegacyHospital(WardScenario):
    def test_hospital_without_wards_keeps_original_flow(self):
        doc = self.trip_document("plain-trip", destination="demo-home", ward=None)
        created = self.act("plain-planner", "request-trip", doc)
        self.assertNotIn("ward", created)
        self.assign("plain-trip", "plan-plain", created["version"])
        self.affirm("carrier-driver", "plain-trip", "plan-plain")
        ready = self.affirm("carrier-escort", "plain-trip", "plan-plain")
        # 无病区医院不能办移床。
        self.fault("forbidden", self.act, "plain-ward", "open-ward-move", {
            "trip": "plain-trip", "version": ready["version"], "move": "no-wards",
            "to_ward": "ward-one", "patient_alias": PATIENT,
        })
        # 原起运流程不变。
        opened = self.open("plain-ward", ready["version"], "pickup", "plain-pickup",
                           trip="plain-trip")
        pickup = self.confirm("carrier-escort", opened["ceremony"])
        self.assertEqual(pickup["to_employer"], "demo-carrier")
        view = self.act("plain-ward", "view-trip", {"trip": "plain-trip"})
        self.assertNotIn("current_ward", view)
        self.assertEqual(view["patient_alias"], PATIENT)
        self.assertTrue(self.gateway.inspect()["ok"])
