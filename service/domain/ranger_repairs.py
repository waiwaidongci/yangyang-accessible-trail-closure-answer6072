"""Plan and track one patrol crew's closure repairs inside a single shift budget.

Repair planning maximizes the number of waiting route questions that regain a
compliant itinerary. When several plans tie on that count, the cheapest total
repair effort wins; remaining ties break deterministically on closure ids.

Closure records are individual notices. A completion receipt only lifts the
single record the crew was assigned: another closure record published later on
the same segment still blocks it. Jobs already started always keep their full
reserved effort, even when the repair cannot reopen the route. Repeating a
completion never withdraws a second record and never deducts effort twice.
"""

import json

from ..errors import ServiceError
from . import detour_network, ranger_notices
from .ranger_notices import identifier, integer

PLANNED = "planned"
STARTED = "started"
DONE = "done"
MAX_ORDERS = 32
MAX_CLOSURES = 48
# Set-cover style planning is inherently exponential in the open candidates;
# one crew shift never carries more than this many simultaneously open records.
PLANNING_CANDIDATE_LIMIT = 24


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS repair_shift(
            shift TEXT PRIMARY KEY,
            budget INTEGER NOT NULL CHECK(budget > 0),
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS repair_order(
            shift TEXT NOT NULL,
            ticket TEXT NOT NULL,
            question TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY(shift, ticket),
            FOREIGN KEY(shift) REFERENCES repair_shift(shift)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS repair_job(
            shift TEXT NOT NULL,
            closure TEXT NOT NULL,
            segment TEXT NOT NULL,
            hours INTEGER NOT NULL CHECK(hours > 0),
            state TEXT NOT NULL CHECK(state IN ('planned','started','done')),
            receipt TEXT,
            changed_at INTEGER NOT NULL,
            PRIMARY KEY(shift, closure),
            FOREIGN KEY(shift) REFERENCES repair_shift(shift)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS repair_job_state ON repair_job(shift,state)")


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def shift_id(data):
    return identifier(data["shift"])


def stamp(data, field="at"):
    return integer(data[field], field)


def repair_hours(value):
    return integer(value, "hours", 1)


def parse_questions(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ORDERS:
        raise ValueError(f"questions must be an array of 1..{MAX_ORDERS} objects")
    parsed = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each question needs a ticket and route query")
        ticket = identifier(item["ticket"])
        question = detour_network.parse_query(item)
        key = (ticket, question["start"], question["end"],
               question["profile"], question["maximum"])
        if key in seen:
            raise ValueError("questions contain duplicates")
        seen.add(key)
        parsed.append((ticket, question))
    return parsed


def parse_hours_table(value):
    if not isinstance(value, list) or len(value) > MAX_CLOSURES:
        raise ValueError(f"closures must be an array of at most {MAX_CLOSURES} objects")
    table = {}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each closure needs an identifier and repair hours")
        closure = identifier(item["closure"])
        if closure in table:
            raise ValueError(f"duplicate repair hours for closure {closure}")
        table[closure] = repair_hours(item["hours"])
    return table


# ---------------------------------------------------------------------------
# State loading
# ---------------------------------------------------------------------------

def load_shift(db, shift):
    row = db.execute("SELECT * FROM repair_shift WHERE shift=?", (shift,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_missing", "No repair shift with this identifier")
    return dict(row)


def load_jobs(db, shift):
    return {row["closure"]: dict(row)
            for row in db.execute("SELECT * FROM repair_job WHERE shift=?", (shift,))}


def load_orders(db, shift):
    rows = db.execute("SELECT * FROM repair_order WHERE shift=? ORDER BY ticket", (shift,))
    return [(row["ticket"], json.loads(row["question"])) for row in rows]


def live_entries(db, at):
    """All effective published records, including audience-restricted ones."""
    return ranger_notices.eligible(db, None, at)


def live_closure_rows(entries):
    rows = [{"closure": item["source"], "segment": item["details"]["segment"],
             "reason": item["details"]["reason"]}
            for item in entries if item["details"]["kind"] == "closure"]
    rows.sort(key=lambda item: item["closure"])
    return rows


def committed_hours(jobs):
    """Effort already spent or firmly reserved: done plus started jobs."""
    return sum(job["hours"] for job in jobs.values()
               if job["state"] in (DONE, STARTED))


# ---------------------------------------------------------------------------
# Route simulation on top of the existing detour engine
# ---------------------------------------------------------------------------

def route_opens(entries, lifted_closures, question):
    """True when the question has a compliant route once named records lift.

    Removing records individually means a segment stays closed while any other
    live closure record on it remains, even after one receipt is issued.
    """
    kept = [item for item in entries if item["source"] not in lifted_closures]
    _, report = detour_network.evaluate(kept, question)
    return report["status"] == "complete"


# ---------------------------------------------------------------------------
# Planning: maximize restored tickets, then minimize effort, deterministic ties
# ---------------------------------------------------------------------------

def best_plan(entries, questions, candidates, started_closures, remaining_hours):
    """Choose candidate closures to repair within the remaining effort budget.

    candidates: sorted list of dicts(closure, segment, hours).
    started_closures: records guaranteed to be finished this shift; they are
    lifted in the simulation but cost nothing from the remaining budget.
    """
    blocked_questions = [
        (ticket, question) for ticket, question in questions
        if not route_opens(entries, set(started_closures), question)
    ]
    if not blocked_questions or not candidates:
        return [], 0, blocked_questions

    candidate_ids = [item["closure"] for item in candidates]
    hours_by_id = {item["closure"]: item["hours"] for item in candidates}
    base_lift = set(started_closures)

    def restored(chosen_ids):
        lifted = base_lift | set(chosen_ids)
        return sum(1 for _, question in blocked_questions
                   if route_opens(entries, lifted, question))

    best = {"ids": (), "restored": 0, "hours": 0}

    def consider(chosen, spent):
        if spent > remaining_hours:
            return
        count = restored(chosen)
        ids = tuple(sorted(chosen))
        if (count > best["restored"]
                or (count == best["restored"] and spent < best["hours"])
                or (count == best["restored"] and spent == best["hours"]
                    and ids < best["ids"])):
            best.update(ids=ids, restored=count, hours=spent)

    def search(index, chosen, spent):
        if index == len(candidates):
            consider(chosen, spent)
            return
        cid = candidate_ids[index]
        next_spent = spent + hours_by_id[cid]
        if next_spent <= remaining_hours:
            search(index + 1, [*chosen, cid], next_spent)  # repair this closure
        search(index + 1, chosen, spent)                     # skip this closure

    search(0, [], 0)
    chosen_ids = list(best["ids"])
    plan = [item for item in candidates if item["closure"] in chosen_ids]
    return plan, best["restored"], blocked_questions


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def open_shift(db, data):
    shift = shift_id(data)
    budget = integer(data["budget"], "budget", 1)
    at = stamp(data)
    questions = parse_questions(data["questions"])
    if db.execute("SELECT 1 FROM repair_shift WHERE shift=?", (shift,)).fetchone():
        raise ServiceError(409, "shift_exists", "This shift identifier is already in use")
    db.execute("INSERT INTO repair_shift(shift,budget,created_at) VALUES(?,?,?)",
               (shift, budget, at))
    db.executemany(
        "INSERT INTO repair_order(shift,ticket,question,created_at) VALUES(?,?,?,?)",
        [(shift, ticket, json.dumps(question, sort_keys=True), at)
         for ticket, question in questions],
    )
    return shift_view(db, shift, at)


def _candidate_closures(db, shift, entries, jobs, hours_table):
    rows = live_closure_rows(entries)
    live_ids = {row["closure"] for row in rows}
    known = set(hours_table)
    candidates = []
    for row in rows:
        closure = row["closure"]
        job = jobs.get(closure)
        if job is not None and job["state"] in (STARTED, DONE):
            # Committed work keeps its locked effort and cannot be re-planned.
            if closure in known and hours_table[closure] != job["hours"]:
                raise ServiceError(422, "hours_conflict",
                                   f"Repair hours for committed closure {closure} are fixed")
            continue
        if closure not in known:
            raise ServiceError(422, "hours_missing",
                               f"Provide repair hours for live closure {closure}")
        candidates.append({"closure": closure, "segment": row["segment"],
                           "hours": hours_table[closure]})
    # Planned jobs whose notices are no longer live release their reservation
    # when the plan is rebuilt; started/done jobs are always retained.
    stale_planned = [closure for closure, job in jobs.items()
                     if closure not in live_ids and job["state"] == PLANNED]
    if stale_planned:
        db.execute(
            "DELETE FROM repair_job WHERE shift=? AND state='planned' AND closure IN ({})".format(
                ",".join("?" for _ in stale_planned)),
            (shift, *stale_planned),
        )
        for closure in stale_planned:
            del jobs[closure]
    unknown = sorted(known - live_ids - set(jobs))
    if unknown:
        raise ServiceError(422, "unknown_closure",
                           f"Closure record is not live and has no job: {unknown[0]}")
    candidates.sort(key=lambda item: item["closure"])
    if len(candidates) > PLANNING_CANDIDATE_LIMIT:
        raise ServiceError(422, "plan_too_large",
                           f"At most {PLANNING_CANDIDATE_LIMIT} open closures can be planned at once")
    return candidates


def review_plan(db, data):
    shift = shift_id(data)
    at = stamp(data)
    load_shift(db, shift)
    hours_table = parse_hours_table(data.get("closures", []))
    jobs = load_jobs(db, shift)
    entries = live_entries(db, at)
    candidates = _candidate_closures(db, shift, entries, jobs, hours_table)

    remaining = jobs_budget(db, shift, jobs)
    started_closures = [closure for closure, job in jobs.items()
                        if job["state"] == STARTED]
    questions = load_orders(db, shift)
    plan, _newly_restored, blocked = best_plan(
        entries, questions, candidates, started_closures, remaining,
    )

    replace_planned_jobs(db, shift, plan, at)
    return recommendation_view(db, shift, at, entries, jobs, plan, blocked)


def jobs_budget(db, shift, jobs):
    shift_row = load_shift(db, shift)
    remaining = shift_row["budget"] - committed_hours(jobs)
    if remaining < 0:
        raise ServiceError(409, "budget_overrun", "Committed repairs exceed the shift budget")
    return remaining


def replace_planned_jobs(db, shift, plan, at):
    db.execute("DELETE FROM repair_job WHERE shift=? AND state=?", (shift, PLANNED))
    db.executemany("""
        INSERT INTO repair_job(shift,closure,segment,hours,state,changed_at)
        VALUES(?,?,?,?,'planned',?)
    """, [(shift, item["closure"], item["segment"], item["hours"], at) for item in plan])


def claim_job(db, data):
    shift = shift_id(data)
    at = stamp(data)
    closure = identifier(data["closure"])
    load_shift(db, shift)
    row = db.execute(
        "SELECT * FROM repair_job WHERE shift=? AND closure=?", (shift, closure),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "job_missing", "No planned repair job for this closure")
    job = dict(row)
    if job["state"] == STARTED:
        return job  # Retried claim keeps the same reservation.
    if job["state"] == DONE:
        raise ServiceError(409, "job_finished", "This repair already has a completion receipt")
    jobs = load_jobs(db, shift)
    if jobs_budget(db, shift, jobs) < job["hours"]:
        raise ServiceError(409, "budget_exhausted",
                           "Not enough shift effort remains to start this repair")
    db.execute("""
        UPDATE repair_job SET state='started', changed_at=?
        WHERE shift=? AND closure=? AND state='planned'
    """, (at, shift, closure))
    return dict(db.execute(
        "SELECT * FROM repair_job WHERE shift=? AND closure=?", (shift, closure),
    ).fetchone())


def complete_job(db, data):
    shift = shift_id(data)
    at = stamp(data)
    closure = identifier(data["closure"])
    load_shift(db, shift)
    row = db.execute(
        "SELECT * FROM repair_job WHERE shift=? AND closure=?", (shift, closure),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "job_missing", "No repair job for this closure")
    job = dict(row)
    if at < job["changed_at"]:
        raise ServiceError(409, "receipt_backdated", "Receipt time precedes the last job change")
    if job["state"] == DONE:
        return job  # Idempotent retry: no second withdrawal, no second deduction.
    if job["state"] != STARTED:
        raise ServiceError(409, "job_not_started", "Only started repairs can be completed")

    receipt = withdraw_closure_record(db, closure)
    db.execute("""
        UPDATE repair_job SET state='done', receipt=?, changed_at=?
        WHERE shift=? AND closure=?
    """, (receipt, at, shift, closure))
    return dict(db.execute(
        "SELECT * FROM repair_job WHERE shift=? AND closure=?", (shift, closure),
    ).fetchone())


def withdraw_closure_record(db, closure):
    """Lift exactly this closure record's live head, if it still has one."""
    head = db.execute("SELECT * FROM source_head WHERE source=?", (closure,)).fetchone()
    if head is None or not head["enabled"]:
        return f"receipt:{closure}:already-clear"
    event = db.execute(
        "INSERT INTO source_change(source,version,change) VALUES(?,?,?)",
        (closure, head["version"], "repair-receipt"),
    )
    db.execute("UPDATE source_head SET enabled=0, generation=? WHERE source=?",
               (event.lastrowid, closure))
    return f"receipt:{closure}:v{head['version']}"


def shift_status(db, data):
    shift = shift_id(data)
    at = stamp(data)
    load_shift(db, shift)
    jobs = load_jobs(db, shift)
    entries = live_entries(db, at)
    orders = []
    for ticket, question in load_orders(db, shift):
        opens = route_opens(entries, set(), question)
        orders.append({"ticket": ticket,
                       "status": "complete" if opens else "unverified"})
    return {
        "shift": shift,
        "budget": load_shift(db, shift)["budget"],
        "committed_hours": committed_hours(jobs),
        "remaining_hours": jobs_budget(db, shift, jobs),
        "jobs": sorted(jobs.values(), key=lambda job: job["closure"]),
        "orders": orders,
    }


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def shift_view(db, shift, at):
    row = load_shift(db, shift)
    return {"shift": shift, "budget": row["budget"], "created_at": row["created_at"],
            "questions": [{"ticket": ticket, **question}
                          for ticket, question in load_orders(db, shift)]}


def recommendation_view(db, shift, at, entries, jobs, plan, blocked):
    remaining = jobs_budget(db, shift, jobs)
    started = {closure for closure, job in jobs.items() if job["state"] == STARTED}
    questions = load_orders(db, shift)
    lifted = started | {item["closure"] for item in plan}
    restored = sum(1 for _, question in questions
                   if route_opens(entries, lifted, question))
    return {
        "shift": shift,
        "at": at,
        "budget": load_shift(db, shift)["budget"],
        "committed_hours": committed_hours(jobs),
        "remaining_hours": remaining,
        "blocked_tickets": [ticket for ticket, _ in blocked],
        "recommendation": [{"closure": item["closure"], "segment": item["segment"],
                            "hours": item["hours"]} for item in plan],
        "plan_hours": sum(item["hours"] for item in plan),
        "restored": restored,
        "total_questions": len(questions),
    }
