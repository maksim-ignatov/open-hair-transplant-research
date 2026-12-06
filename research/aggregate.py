"""Public ranking inputs derived from reviewed pilot cases."""

from decimal import Decimal
import re

from .model import choices, day, integer, items, keys, read_json, require, value
from .score import aggregate_score, outcomes, reporting_period, summarize


PUBLIC_NAME = re.compile(r"[^W_][^W_]*(?:[ .,'’()&+\-–]+[^\W_]+)*[.)]?", re.UNICODE)
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


def export_rankings(data):
    config = data.config
    require(config["stage"] == "pilot", "rankings export requires a local pilot")
    as_of, first_year = reporting_period(data)
    require(as_of, "rankings export requires a dated pilot snapshot")
    rows = []
    mature_outcomes = outcomes(data, result_min_followup=12)
    for (country, category, entity, aspect), early_contributions in sorted(outcomes(data).items()):
        if category != "all" or aspect != "result":
            continue
        mature = mature_outcomes.get((country, category, entity, aspect), [])
        contributions = mature or early_contributions
        baseline = summarize(data, contributions, "baseline")
        if baseline.score is None:
            continue
        strict = summarize(data, contributions, "strict") if mature else None
        subject = data.entities[entity]
        rows.append({
            "country": country,
            "kind": subject["kind"],
            "name": subject["name"],
            "city": subject.get("city"),
            "baseline": signal_input(baseline),
            "strict": signal_input(strict) if strict and strict.score is not None else None,
            "followup": "mature" if mature else "early",
        })
    snapshot = {
        "schema": 1, "methodology": config["version"], "as_of": as_of,
        "first_year": first_year, "subjects": rows,
    }
    validate_rankings(snapshot, config)
    return snapshot


def signal_input(signal):
    return {
        "groups": signal.count,
        "weight": format(signal.weight, "f"),
        "signed_weight": format(signal.signed_weight, "f"),
    }


def read_rankings(path, config):
    if not path.exists():
        return None
    require(config["stage"] == "ratings", "public rankings require the ratings stage")
    snapshot = read_json(path)
    validate_rankings(snapshot, config)
    return snapshot


def validate_rankings(snapshot, config):
    keys(snapshot, "schema methodology as_of first_year subjects")
    require(type(snapshot["schema"]) is int and snapshot["schema"] == 1, "unsupported rankings schema")
    require(snapshot["methodology"] == config["version"], "rankings methodology version differs from configuration")
    as_of = day(snapshot["as_of"])
    require(integer(snapshot["first_year"], 1) == as_of.year - config["current_window_years"] + 1,
            "rankings window differs from configuration")
    seen = set()
    for row in items(snapshot["subjects"]):
        keys(row, "country kind name city baseline strict", "followup")
        choices(row.get("followup", "mature"), {"mature", "early"})
        require(row.get("followup", "mature") != "early" or row["strict"] is None,
                "early-only rankings cannot have a strict score")
        country = choices(row["country"], config["countries"])
        kind = choices(row["kind"], {"clinic", "surgeon"})
        name = value(row["name"], PUBLIC_NAME)
        city = row["city"]
        if kind == "clinic":
            value(city, PUBLIC_NAME)
        else:
            require(city is None, "surgeon rankings are grouped by country of operation")
        identity = country, kind, name.casefold(), (city or "").casefold()
        require(identity not in seen, "duplicate rankings subject")
        seen.add(identity)
        ranking_score(config, row["baseline"])
        if row["strict"] is not None:
            ranking_score(config, row["strict"], strict=True)


def ranking_score(config, signal, *, strict=False):
    keys(signal, "groups weight signed_weight")
    groups = integer(signal["groups"], 1)
    weight = Decimal(value(signal["weight"], NUMBER))
    signed = Decimal(value(signal["signed_weight"], NUMBER))
    require(0 < weight <= groups and abs(signed) <= weight, "invalid aggregate outcome weights")
    score = aggregate_score(config, groups, weight, signed, strict=strict)
    require(score is not None, "rankings signal is below the publication threshold")
    return score
