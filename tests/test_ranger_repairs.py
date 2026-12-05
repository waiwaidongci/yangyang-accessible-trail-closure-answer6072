"""Patrol repair shift: budget-aware closure repair planning and receipts."""

from tests.business_support import DeskCase


def segment(source, seg, start, end, meters, grade=6, width=110, surface="paved"):
    return {"source": source, "version": 1, "caption": f"survey {seg}",
            "effective": 0, "expires": None, "audience": "field",
            "details": {"kind": "segment", "segment": seg, "start": start, "end": end,
                        "meters": meters, "grade": grade, "width": width, "surface": surface}}


def closure(source, seg, reason="flood"):
    return {"source": source, "version": 1, "caption": f"closure {seg}",
            "effective": 0, "expires": None, "audience": "field",
            "details": {"kind": "closure", "segment": seg, "reason": reason}}


def question(ticket, start="gate", end="pond", profile="wheelchair", maximum=2000):
    return {"ticket": ticket, "start": start, "end": end,
            "profile": profile, "maximum": maximum}


PARALLEL = [
    segment("seg-shore", "shore", "gate", "pond", 600),
    segment("seg-hill", "hill", "gate", "pond", 400),
]
SERIAL = [
    segment("seg-shore", "shore", "gate", "mid", 300),
    segment("seg-hill", "hill", "mid", "pond", 300),
]


class RepairCase(DeskCase):
    def setUp(self):
        super().setUp()
        self.clock = 1000

    def tick(self):
        self.clock += 10
        return self.clock

    def now(self):
        return self.clock

    def grant(self):
        self.call("grant-desk", {"desk": "operator", "revision": 1,
                                 "allow": ["field"], "deny": []})

    def publish_network(self, records):
        self.grant()
        for record in records:
            self.call("publish-source", record)

    def add_closure(self, source, seg, reason="flood"):
        self.call("publish-source", closure(source, seg, reason))

    def open_shift(self, shift="shift-1", budget=10, tickets=("q1", "q2"), questions=None):
        payload = questions if questions is not None else [question(t) for t in tickets]
        return self.call("open-repair-shift", {
            "shift": shift, "budget": budget, "at": self.now(), "questions": payload,
        })

    def hours(self, table):
        return [{"closure": cid, "hours": value} for cid, value in table.items()]

    def review(self, table, shift="shift-1", at=None):
        return self.call("review-repair-plan", {
            "shift": shift, "at": self.now() if at is None else at,
            "closures": self.hours(table),
        })

    def claim(self, cid, shift="shift-1", at=None):
        return self.call("claim-repair-job",
                         {"shift": shift, "closure": cid, "at": self.now() if at is None else at})

    def complete(self, cid, shift="shift-1", at=None, token=None):
        when = self.tick() if at is None else at
        return self.call("complete-repair-job",
                         {"shift": shift, "closure": cid, "at": when}, token)

    def status(self, shift="shift-1", at=None):
        return self.call("repair-shift-status",
                         {"shift": shift, "at": self.now() if at is None else at})

    def recommendation(self, result):
        return [item["closure"] for item in result["recommendation"]]

    def source_head(self, source):
        with self.app.storage.connection() as db:
            return dict(db.execute(
                "SELECT * FROM source_head WHERE source=?", (source,)).fetchone())

    def insert_planned_job(self, shift, cid, seg, hours_value):
        with self.app.storage.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                INSERT INTO repair_job(shift,closure,segment,hours,state,changed_at)
                VALUES(?,?,?,?,'planned',?)
            """, (shift, cid, seg, hours_value, self.now()))
            db.commit()


class PlanningObjective(RepairCase):
    def test_picks_cheapest_when_one_repair_restores_every_ticket(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        plan = self.review({"c-shore": 5, "c-hill": 3})
        self.assertEqual(self.recommendation(plan), ["c-hill"])  # same count, less effort
        self.assertEqual(plan["restored"], 2)
        self.assertEqual(plan["plan_hours"], 3)
        self.assertEqual(plan["remaining_hours"], 10)

    def test_maximizes_restored_tickets_before_saving_effort(self):
        # Shore runs gate->pond directly; the ridge reaches pond through saddle.
        net = [
            segment("seg-shore", "shore", "gate", "pond", 600),
            segment("seg-ridge-a", "ridge-a", "gate", "saddle", 300),
            segment("seg-ridge-b", "ridge-b", "saddle", "pond", 300),
        ]
        self.publish_network(net)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-ridge-a", "ridge-a")
        self.add_closure("c-ridge-b", "ridge-b")
        questions = [question("q-pond"), question("q-saddle", end="saddle")]
        self.open_shift(budget=10, questions=questions)
        plan = self.review({"c-shore": 4, "c-ridge-a": 3, "c-ridge-b": 5})
        # ridge-a alone only restores q-saddle; shore alone only q-pond. Both
        # tickets need ridge-a plus shore (cheaper than ridge-a plus ridge-b).
        self.assertEqual(set(self.recommendation(plan)), {"c-shore", "c-ridge-a"})
        self.assertEqual(plan["restored"], 2)
        # A tight budget cannot reach two tickets; it still takes the cheapest one.
        self.open_shift(shift="shift-2", budget=6, questions=questions)
        plan2 = self.review({"c-shore": 4, "c-ridge-a": 3, "c-ridge-b": 5}, shift="shift-2")
        self.assertEqual(plan2["restored"], 1)
        self.assertEqual(self.recommendation(plan2), ["c-ridge-a"])

    def test_budget_cap_excludes_unaffordable_even_if_it_helps(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=4)
        plan = self.review({"c-shore": 9, "c-hill": 3})
        self.assertEqual(self.recommendation(plan), ["c-hill"])
        self.assertEqual(plan["restored"], 2)

    def test_deterministic_tie_break_by_closure_identifier(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        plan = self.review({"c-shore": 4, "c-hill": 4})
        self.assertEqual(self.recommendation(plan), ["c-hill"])

    def test_no_affordable_repair_yields_empty_plan(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=2)
        plan = self.review({"c-shore": 5, "c-hill": 3})
        self.assertEqual(plan["recommendation"], [])
        self.assertEqual(plan["restored"], 0)
        self.assertEqual(plan["blocked_tickets"], ["q1", "q2"])


class ReplanningAndCommitment(RepairCase):
    def test_new_closure_before_start_can_swap_the_plan(self):
        # Two gate->pond routes, plus a ridge needed by a separate saddle order.
        net = PARALLEL + [segment("seg-ridge-a", "ridge-a", "gate", "saddle", 300)]
        self.publish_network(net)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        questions = [question("q-pond"), question("q-saddle", end="saddle")]
        self.open_shift(budget=10, questions=questions)
        first = self.review({"c-shore": 2, "c-hill": 5})
        self.assertEqual(self.recommendation(first), ["c-shore"])  # cheapest full fix
        # A fresh closure appears before work starts; hours never change, but the
        # plan can still be re-optimized toward the newly blocked saddle order.
        self.add_closure("c-ridge-a", "ridge-a")
        second = self.review({"c-shore": 2, "c-hill": 5, "c-ridge-a": 2})
        # c-shore + c-ridge-a (4 hours) is the unique cheapest way to restore
        # both orders; the previous single c-shore plan left q-saddle unverified.
        self.assertEqual(set(self.recommendation(second)), {"c-shore", "c-ridge-a"})

    def test_started_job_keeps_full_reservation_even_if_route_stays_blocked(self):
        # Serial chain: repairing hill alone cannot reopen the gate->pond route
        # because shore upstream is still closed.
        self.publish_network(SERIAL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=6)
        plan = self.review({"c-shore": 4, "c-hill": 3})
        # Neither repair alone restores the route, so the planner owes no work;
        # claim the hill job explicitly to reserve its effort.
        self.insert_planned_job("shift-1", "c-hill", "hill", 3)
        self.claim("c-hill")
        again = self.review({"c-shore": 4, "c-hill": 3})
        self.assertEqual(again["remaining_hours"], 3)
        self.assertEqual(again["recommendation"], [])  # 4-hour shore job no longer fits
        self.assertEqual(again["committed_hours"], 3)
        self.complete("c-hill")
        state = self.status()
        self.assertEqual(state["committed_hours"], 3)
        self.assertEqual(state["remaining_hours"], 3)
        self.assertTrue(all(o["status"] == "unverified" for o in state["orders"]))

    def test_started_reservation_blocks_a_larger_follow_up_job(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=5)
        self.review({"c-shore": 5, "c-hill": 3})
        self.claim("c-hill")  # remaining budget falls to 2
        # A legacy/edge planned job exceeding the remaining effort is rejected.
        self.insert_planned_job("shift-1", "c-extra", "shore", 4)
        error = self.assertStatus(
            409, "claim-repair-job",
            {"shift": "shift-1", "closure": "c-extra", "at": self.now()})
        self.assertEqual(error.code, "budget_exhausted")

    def test_started_hours_are_fixed_and_cannot_be_requoted(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 5, "c-hill": 4})
        self.claim("c-hill")
        error = self.assertStatus(
            422, "review-repair-plan",
            {"shift": "shift-1", "at": self.now(),
             "closures": [{"closure": "c-shore", "hours": 5},
                          {"closure": "c-hill", "hours": 2}]})
        self.assertEqual(error.code, "hours_conflict")

    def test_planned_job_can_be_requoted_and_replanned_before_claim(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 2, "c-hill": 5})
        # Before any claim, the same notices may carry revised effort estimates.
        revised = self.review({"c-shore": 6, "c-hill": 2})
        self.assertEqual(self.recommendation(revised), ["c-hill"])
        job = next(j for j in self.status()["jobs"] if j["closure"] == "c-hill")
        self.assertEqual(job["hours"], 2)
        self.assertEqual(job["state"], "planned")


class ReceiptSemantics(RepairCase):
    def test_receipt_lifts_only_its_own_record_on_shared_segment(self):
        self.publish_network(PARALLEL)
        # Two records block shore; hill repair is priced out of the budget, so
        # reopening the route requires clearing BOTH shore records.
        self.add_closure("c-early", "shore")
        self.add_closure("c-late", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=5)
        plan = self.review({"c-early": 2, "c-late": 2, "c-hill": 9})
        self.assertEqual(set(self.recommendation(plan)), {"c-early", "c-late"})
        self.claim("c-early")
        self.complete("c-early")
        # The first receipt is in, but the later record on the same segment and
        # the hill closure still obstruct every route.
        self.assertTrue(all(o["status"] == "unverified" for o in self.status()["orders"]))
        self.assertEqual(self.source_head("c-late")["enabled"], 1)
        self.assertEqual(self.source_head("c-early")["enabled"], 0)
        # Clearing the later record is what finally reopens shore.
        self.claim("c-late")
        self.complete("c-late")
        self.assertTrue(all(o["status"] == "complete" for o in self.status()["orders"]))

    def test_completion_retry_does_not_double_deduct_or_rewithdraw(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 9, "c-hill": 4})
        self.claim("c-hill")
        first = self.complete("c-hill")
        self.assertEqual(first["state"], "done")
        self.assertTrue(first["receipt"].startswith("receipt:c-hill:v"))
        replay = self.complete("c-hill", token="receipt-key-1")
        self.assertEqual(replay, first)
        plain_retry = self.complete("c-hill")
        self.assertEqual(plain_retry, first)
        state = self.status()
        self.assertEqual(state["committed_hours"], 4)
        self.assertEqual(state["remaining_hours"], 6)
        self.assertEqual(self.source_head("c-hill")["enabled"], 0)

    def test_cannot_complete_a_planned_job_without_claim(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 5, "c-hill": 4})
        error = self.assertStatus(
            409, "complete-repair-job",
            {"shift": "shift-1", "closure": "c-hill", "at": self.now()})
        self.assertEqual(error.code, "job_not_started")

    def test_claim_retry_is_idempotent(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 5, "c-hill": 4})
        first = self.claim("c-hill")
        second = self.claim("c-hill")
        self.assertEqual(first, second)
        self.assertEqual(second["state"], "started")


class ReadbackRecommendation(RepairCase):
    def test_readback_uses_remaining_hours_and_still_blocked_orders(self):
        # Serial chain: after hill is cleared, shore still blocks and the
        # remaining budget determines the next recommendation.
        self.publish_network(SERIAL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=9)
        self.insert_planned_job("shift-1", "c-hill", "hill", 4)
        self.claim("c-hill")
        self.complete("c-hill")
        readback = self.review({"c-shore": 5, "c-hill": 4})
        self.assertEqual(readback["remaining_hours"], 5)
        self.assertEqual(self.recommendation(readback), ["c-shore"])
        self.assertEqual(readback["blocked_tickets"], ["q1", "q2"])

    def test_completed_repair_opens_route_for_all_matching_orders(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 9, "c-hill": 4})
        self.claim("c-hill")
        self.complete("c-hill")
        self.assertTrue(all(o["status"] == "complete" for o in self.status()["orders"]))

    def test_withdrawn_planned_job_is_released_on_replan(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        self.review({"c-shore": 5, "c-hill": 4})
        self.call("withdraw-source", {"source": "c-hill", "version": 1})
        # A fresh hill notice keeps that route blocked, while the old planned
        # job for the withdrawn record must be released rather than retained.
        self.add_closure("c-hill-2", "hill")
        plan = self.review({"c-shore": 5, "c-hill-2": 4})
        self.assertEqual(self.recommendation(plan), ["c-hill-2"])
        closures = {j["closure"] for j in self.status()["jobs"]}
        self.assertNotIn("c-hill", closures)
        self.assertIn("c-hill-2", closures)


class InputValidation(RepairCase):
    def test_missing_hours_for_live_closure_rejected(self):
        self.publish_network(PARALLEL)
        self.add_closure("c-shore", "shore")
        self.add_closure("c-hill", "hill")
        self.open_shift(budget=10)
        error = self.assertStatus(
            422, "review-repair-plan",
            {"shift": "shift-1", "at": self.now(), "closures": []})
        self.assertEqual(error.code, "hours_missing")

    def test_unknown_closure_identifier_rejected(self):
        self.publish_network(PARALLEL)
        self.open_shift(budget=10)
        error = self.assertStatus(
            422, "review-repair-plan",
            {"shift": "shift-1", "at": self.now(),
             "closures": [{"closure": "ghost", "hours": 2}]})
        self.assertEqual(error.code, "unknown_closure")

    def test_duplicate_shift_rejected(self):
        self.publish_network(PARALLEL)
        self.open_shift()
        self.assertStatus(409, "open-repair-shift",
                          {"shift": "shift-1", "budget": 5, "at": self.now(),
                           "questions": [question("q1")]})

    def test_claim_unknown_job_rejected(self):
        self.publish_network(PARALLEL)
        self.open_shift()
        self.assertStatus(404, "claim-repair-job",
                          {"shift": "shift-1", "closure": "nope", "at": self.now()})

    def test_bad_budget_rejected(self):
        self.publish_network(PARALLEL)
        self.assertStatus(422, "open-repair-shift",
                          {"shift": "shift-x", "budget": 0, "at": self.now(),
                           "questions": [question("q1")]})
