"""Select a subject's recorded history and measure coverage of its search plans."""

from collections import defaultdict

from .model import pending_followups, plan_digest, plan_query_key, require, visit_key
from .score import Contribution, independent_groups


def latest_visits(data, refs):
    latest = {}
    for ref in sorted(refs, key=lambda ref: (data.visits[ref]["at"], ref), reverse=True):
        latest.setdefault(visit_key(data.visits[ref]), ref)
    return latest.values()


def _run_country(data, ref):
    return data.runs[ref.split(":")[0]]["scope"]["country"]


def _visit_roots(data, country):
    roots = {}
    for ref, visit in data.visits.items():
        if _run_country(data, ref) == country:
            roots[ref] = roots[visit["previous"]] if "previous" in visit else ref
    return roots


def _independent_operations(data, entity, country):
    operations = []
    for ref, case in data.active_cases().items():
        if case["status"] != "accepted" or _run_country(data, ref) != country:
            continue
        conclusions = [c for c in case["conclusions"] if data.entity_id(c["entity"]) == entity]
        if conclusions:
            supports = tuple(sorted({support for c in conclusions for support in c["supports"]}))
            operations.append(Contribution(ref, conclusions[0]["direction"], supports,
                                           tuple(case["dependencies"])))
    return len(independent_groups(data, operations))


def _query_coverage(query, attempts):
    ordered = [attempt for _, attempt in sorted(attempts, key=lambda item: (item[1]["at"], item[0]), reverse=True)]
    latest = ordered[0] if ordered else None
    accessible = next((attempt for attempt in ordered if attempt["status"] != "blocked"), None)
    limit = query["depth"]
    if accessible and accessible["status"] == "empty":
        limit = 0
    elif accessible and accessible.get("exhausted"):
        limit = max(position["rank"] for position in accessible["positions"])
    ranks = {position["rank"] for attempt in ordered for position in attempt["positions"]}
    remaining = [rank for rank in range(1, limit + 1) if rank not in ranks]
    if latest is None:
        status = "pending"
    elif latest["status"] == "blocked":
        status = "blocked"
    else:
        status = "partial" if remaining else "checked"
    return {
        **query, "status": status,
        "last_checked_at": latest["at"] if latest else None,
        "checked_ranks": sorted(ranks), "remaining_ranks": remaining,
    }


def _unavailable_visits(data, refs):
    return [{"ref": ref, **data.visits[ref]} for ref in latest_visits(data, refs)
            if data.visits[ref]["status"] != "read"]


def _plan_coverage(data, plan, runs, roots):
    attempts = defaultdict(list)
    plan_roots = set()
    for run in runs:
        if run["scope"].get("plan") != plan["id"]:
            continue
        for index, query in enumerate(run["queries"]):
            attempts[plan_query_key(query)].append(((run["id"], index), query))
        plan_roots.update(roots[f"{run['id']}:{visit['id']}"] for visit in run.get("visits", []))
    queries = [_query_coverage(query, attempts[plan_query_key(query)]) for query in plan["queries"]]
    visits = [ref for ref, root in roots.items() if root in plan_roots]
    timestamps = [query["last_checked_at"] for query in queries if query["last_checked_at"]]
    timestamps.extend(data.visits[ref]["at"] for ref in visits)
    checked = sum(query["status"] == "checked" for query in queries)
    return {
        **plan, "digest": plan_digest(plan), "queries": queries,
        "planned_queries": len(queries), "checked_queries": checked,
        "remaining_queries": len(queries) - checked,
        "last_checked_at": max(timestamps, default=None),
        "unavailable_visits": _unavailable_visits(data, visits),
    }


def entity_history(data, requested, country, plan_id=None):
    entity = data.select_entity(requested, country)
    plans = [plan for plan in data.entity_plans.values()
             if plan["country"] == country and data.entity_id(plan["entity"]) == entity]
    if plan_id is not None:
        plans = [plan for plan in plans if plan["id"] == plan_id]
        require(plans, f"plan {plan_id} is not assigned to {requested} in {country}")

    runs = [run for run in data.runs.values() if run["scope"]["country"] == country]
    targeted = [run for run in runs if data.entity_id(run["scope"].get("entity")) == entity]
    targeted_ids = {run["id"] for run in targeted}
    reports = [ref for ref, report in data.reports.items()
               if _run_country(data, ref) == country
               and any(data.entity_id(target["entity"]) == entity for target in report["targets"])]
    roots = _visit_roots(data, country)
    related_roots = {roots[data.reports[ref]["visit"]] for ref in reports}
    related_roots.update(root for ref, root in roots.items() if ref.split(":")[0] in targeted_ids)
    visits = {ref for ref, root in roots.items() if root in related_roots}
    segments = {visit_key(data.visits[ref]) for ref in visits}
    pending = {ref: reason for ref, reason in pending_followups(data).items()
               if ref in roots and visit_key(data.visits[ref]) in segments}
    visits.update(pending)

    queries = [
        {"run": run["id"], "entity": run["scope"].get("entity"), "plan": run["scope"].get("plan"), **query}
        for run in runs
        for query in run.get("queries", [])
        if run["id"] in targeted_ids
        or any(position["visit"] in visits for position in query.get("positions", []))
    ]
    timestamps = [query["at"] for query in queries]
    timestamps.extend(data.visits[ref]["at"] for ref in visits)
    return {
        "entity": {
            "requested_id": requested, "resolved_id": entity, "country": country, **data.entities[entity],
        },
        "report_refs": sorted(reports),
        "independent_operations": _independent_operations(data, entity, country),
        "queries": queries,
        "plans": [_plan_coverage(data, plan, targeted, roots) for plan in plans],
        "last_checked_at": max(timestamps, default=None),
        "last_rechecked_at": max((data.visits[ref]["at"] for ref in visits
                                  if "previous" in data.visits[ref]), default=None),
        "unavailable_visits": _unavailable_visits(data, visits),
        "open_followups": [{"ref": ref, "reason": pending[ref]} for ref in sorted(pending)],
    }, visits
