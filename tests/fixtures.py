"""Create an offline pilot with imaginary entities and reserved example URLs."""

import argparse
from datetime import date
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ACCOUNT = "a" * 64
SEARCH = "2026-12-01-search-tr"
SECOND_SEARCH = "2026-12-02-search-tr"
REVIEW = "2026-12-03-review-tr"
RECHECK = "2026-12-04-recheck-tr"


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def batch(identifier, mode, scope=None):
    stamp = date.fromisoformat(identifier[:10]).isoformat()
    return {
        "schema": 1,
        "id": identifier,
        "mode": mode,
        "provenance": {
            "operator": "fixture-owner", "agent": "fixture", "model": "synthetic",
            "session": identifier, "protocol": "0.1", "base_commit": "0" * 40,
            "started_at": f"{stamp}T11:00:00Z", "finished_at": f"{stamp}T12:00:00Z",
        },
        "scope": {
            "country": "TR", "languages": ["tr", "en"], "from": "2022-01-01",
            "through": "2026-12-01", "focus": "imaginary hairlines",
            **(scope or {}),
        },
    }


def visit(identifier, number, run):
    return {
        "id": identifier, "url": f"https://forum{number}.example/thread/17",
        "at": run["provenance"]["started_at"], "status": "read",
        "coverage": "posts 1–40", "note": "Imaginary source.",
    }


def report(identifier, run, visit_id, platform, tag, locator="#post-10"):
    return {
        "id": identifier, "visit": f"{run['id']}:{visit_id}", "locator": locator, "language": "tr",
        "published_on": "2025-03-15", "basis": "documented_patient_case",
        "summary": "An invented patient account.", "followup_months": 14,
        "author": {"platform": platform, "tag": tag},
        "targets": [{"entity": f"{SEARCH}:clinic", "role": "facility"},
                    {"entity": f"{SEARCH}:surgeon", "role": "operator"}],
    }


def decision(identifier, refs, direction, extra=None):
    return {
        "id": identifier, "status": "accepted", "procedure_year": 2024,
        "reports": refs, "tags": ["method:fue", "area:hairline", "goal:primary"],
        "supersedes": [], "dependencies": [], "reason": "Independent fixture review.",
        "conclusions": [
            {"entity": f"{SEARCH}:{entity}", "aspect": "result", "direction": direction,
             "supports": refs[:1], "reason": "The fixture supports this role and direction."}
            for entity in ("clinic", "surgeon")
        ],
        **(extra or {}),
    }


def populate(root):
    paths = root / "data/runs"
    paths.mkdir(parents=True)
    config = json.loads((REPO / "data/methodology.json").read_text(encoding="utf-8"))
    config["stage"] = "pilot"
    write_json(root / "data/methodology.json", config)
    (root / "README.md").write_text(
        "# Synthetic pilot\n\n<!-- research:begin -->\n<!-- research:end -->\n",
        encoding="utf-8",
    )

    first = batch(SEARCH, "search")
    first["queries"] = [
        {"resource": "Imaginary forum", "language": "tr", "text": "synthetic test search", "sort": "new",
         "at": first["provenance"]["started_at"], "depth": 10, "status": "read"},
    ]
    first["entities"] = [
        {"id": "clinic", "kind": "clinic", "name": "Вымышленная клиника", "aliases": [],
         "country": "TR", "city": "Вымышленный город"},
        {"id": "surgeon", "kind": "surgeon", "name": "Вымышленный хирург", "aliases": []},
    ]
    first["visits"] = [visit(f"visit-{index}", index, first) for index in range(1, 5)]
    first["reports"] = [
        report("one", first, "visit-1", "forum-one", ACCOUNT),
        report("two", first, "visit-2", "forum-two", ACCOUNT),
        report("three", first, "visit-3", "forum-three", "c" * 64),
        {
            "id": "notice", "visit": f"{SEARCH}:visit-4", "locator": "#notice-1", "language": "tr",
            "published_on": "2025-05-03", "basis": "official_record", "summary": "Imaginary notice.",
            "followup_months": None, "author": None,
            "targets": [{"entity": f"{SEARCH}:clinic", "role": "mentioned"}],
        },
    ]
    first["reports"][0]["price"] = {"amount": 1400, "currency": "EUR", "kind": "paid",
                                    "included": "Only a fictional procedure.",
                                    "as_of": "2024-01-15", "grafts": 2200}
    second = batch(SECOND_SEARCH, "search")
    second["queries"] = [
        {"resource": "Imaginary forum", "language": "tr", "text": "second review", "sort": "new",
         "at": second["provenance"]["started_at"], "depth": 4, "status": "read"},
    ]
    second["visits"] = [visit("repeat", 1, second)]
    second["reports"] = [report("repeat", second, "repeat", "forum-one", ACCOUNT)]

    review = batch(REVIEW, "reconcile")
    review["cases"] = [
        decision("one", [f"{SEARCH}:one", f"{SECOND_SEARCH}:repeat"], "positive"),
        decision("two", [f"{SEARCH}:two"], "positive"),
        decision("three", [f"{SEARCH}:three"], "negative"),
    ]
    review["alerts"] = [{
        "id": "notice", "entity": f"{SEARCH}:clinic", "kind": "restriction", "status": "current",
        "source": f"{SEARCH}:notice", "supersedes": None, "reason": "Synthetic editorial decision.",
    }]
    for package in (first, second, review):
        write_json(paths / f"{package['id']}.json", package)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    populate(args.root)
