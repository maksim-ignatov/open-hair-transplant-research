"""Deterministic outcome summaries from reviewed and independent cases."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from unicodedata import normalize
from urllib.parse import urlsplit

from .model import source_key, visit_key


DIRECTIONS = {"positive": 1, "mixed": 0, "negative": -1}


@dataclass(frozen=True)
class Contribution:
    case_ref: str
    direction: str
    reports: tuple
    dependencies: tuple


@dataclass(frozen=True)
class Signal:
    score: Decimal | None
    positive: int
    mixed: int
    negative: int
    weight: Decimal
    signed_weight: Decimal

    @property
    def count(self):
        return self.positive + self.mixed + self.negative


def stale_reports(data):
    adverse = {}
    for visit in data.visits.values():
        if visit.get("verdict") in {"changed", "unavailable"}:
            key = visit_key(visit)
            adverse[key] = max(adverse.get(key, ""), visit["at"])
    return {
        ref for ref, report in data.reports.items()
        if adverse.get(visit_key(data.visits[report["visit"]]), "") > data.visits[report["visit"]]["at"]
    }


def case_categories(config, tags):
    facets = {tag.split(":")[0] for tag in config["categories"]}
    known = {tag.split(":")[0] for tag in tags}
    return ("all", *tags, *(f"{facet}:unknown" for facet in sorted(facets - known)))


def reporting_period(data):
    latest_run = max((run["provenance"]["finished_at"][:10] for run in data.runs.values()), default="")
    as_of = max(latest_run, data.config.get("report_as_of") or "")
    if not as_of:
        return "", None
    return as_of, int(as_of[:4]) - data.config["current_window_years"] + 1


def case_period(case, first_year):
    year = case["procedure_year"]
    if year is None:
        return "undated"
    return "historical" if first_year is not None and year < first_year else "current"


def outcomes(data, filters=(), *, result_min_followup=None):
    """Collect eligible contributions by country, cohort, entity and outcome."""
    buckets = defaultdict(list)
    stale = stale_reports(data)
    _, first_year = reporting_period(data)
    filters = set(filters)
    for case_ref, case in sorted(data.active_cases().items()):
        if case["status"] != "accepted" or case_period(case, first_year) != "current":
            continue
        categories = case_categories(data.config, case["tags"])
        if not filters.issubset(categories):
            continue
        country = data.runs[case_ref.split(":")[0]]["scope"]["country"]
        for conclusion in case["conclusions"]:
            if stale.intersection(conclusion["supports"]):
                continue
            minimum = data.config["aspects"][conclusion["aspect"]]["min_followup_months"]
            if conclusion["aspect"] == "result" and result_min_followup is not None:
                minimum = result_min_followup
            supports = tuple(
                ref for ref in conclusion["supports"]
                if not minimum or (data.reports[ref]["followup_months"] or 0) >= minimum
            )
            if not supports:
                continue
            entity = data.entity_id(conclusion["entity"])
            contribution = Contribution(case_ref, conclusion["direction"], supports, tuple(case["dependencies"]))
            for tag in categories:
                buckets[country, tag, entity, conclusion["aspect"]].append(contribution)
    if result_min_followup is None and data.config["aspects"]["result"]["min_followup_months"] < 12:
        mature = outcomes(data, filters, result_min_followup=12)
        for key, contributions in mature.items():
            if key[3] == "result":
                buckets[key] = contributions
    return buckets


def independence_keys(data, contribution, conservative):
    for dependency in contribution.dependencies:
        yield ("reviewed", dependency)
    for ref in contribution.reports:
        report = data.reports[ref]
        author = report["author"]
        if author:
            yield ("account", author["platform"], author["tag"])
            if conservative:
                yield ("handle", author["tag"])
        else:
            yield ("unknown-author", source_key(data, report)[0])


def report_weight(data, ref, profile):
    report = data.reports[ref]
    url = data.visits[report["visit"]]["url"]
    modifier = data.config["source_multipliers"].get(urlsplit(url).hostname, 1)
    return profile[report["basis"]] * modifier


def independent_groups(data, contributions, *, match_cross_platform=False):
    parents = list(range(len(contributions)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    first_seen = {}
    for index, contribution in enumerate(contributions):
        for key in independence_keys(data, contribution, conservative=match_cross_platform):
            parents[root(index)] = root(first_seen.setdefault(key, index))

    groups = defaultdict(list)
    for index, contribution in enumerate(contributions):
        groups[root(index)].append(contribution)
    return groups.values()


def summarize(data, contributions, profile, *, match_cross_platform=None):
    """Score one cohort with a weight profile and an optional linkage override."""
    config = data.config
    weights = config["weights"][profile]
    if match_cross_platform is None:
        match_cross_platform = profile == "strict"
    weighted = {}
    for contribution in contributions:
        weight = max(report_weight(data, ref, weights) for ref in contribution.reports)
        if weight:
            weighted[contribution] = weight
    groups = independent_groups(data, list(weighted), match_cross_platform=match_cross_platform)
    count = dict.fromkeys(DIRECTIONS, 0)
    weight_sum = signed_sum = Decimal(0)
    for group in groups:
        directions = {contribution.direction for contribution in group}
        direction = directions.pop() if len(directions) == 1 else "mixed"
        weight = max(weighted[contribution] for contribution in group)
        count[direction] += 1
        weight_sum += weight
        signed_sum += weight * DIRECTIONS[direction]
    score = aggregate_score(config, len(groups), weight_sum, signed_sum, strict=profile == "strict")
    return Signal(score, count["positive"], count["mixed"], count["negative"], weight_sum, signed_sum)


def aggregate_score(config, groups, weight, signed_weight, *, strict=False):
    min_groups = config.get("strict_minimum_independent_groups", config["minimum_independent_groups"]) if strict else config["minimum_independent_groups"]
    min_weight = config.get("strict_minimum_total_weight", config["minimum_total_weight"]) if strict else config["minimum_total_weight"]
    if groups < min_groups or weight < min_weight:
        return None
    return 50 * (1 + signed_weight / (Decimal(config["prior_weight"]) + weight))


def possible_links(data):
    """Suggest comparisons without inferring a person's cross-platform identity."""
    handles = defaultdict(lambda: defaultdict(list))
    names = defaultdict(set)
    precise = defaultdict(list)
    for ref, report in sorted(data.reports.items()):
        if report["author"]:
            author = report["author"]
            handles[author["tag"]][author["platform"]].append(ref)
        precise[source_key(data, report)].append(ref)
    for ref, entity in data.entities.items():
        for name in (entity["name"], *entity["aliases"]):
            key = " ".join(normalize("NFKC", name).casefold().split())
            names[entity["kind"], key].add(data.entity_id(ref))
    return {
        "same_source": [refs for refs in precise.values() if len(refs) > 1],
        "cross_platform_handle": [dict(platforms) for platforms in handles.values() if len(platforms) > 1],
        "entity_name": [sorted(refs) for refs in names.values() if len(refs) > 1],
    }
