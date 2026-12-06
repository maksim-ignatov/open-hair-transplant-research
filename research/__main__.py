"""Local command line for collecting, checking, and publishing research."""

import argparse
from collections import Counter
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from shutil import copytree
import sys

from .aggregate import export_rankings, read_rankings
from .scorecards import read_scorecards
from .captions import read_captions
from .entity_search import entity_history, latest_visits
from .model import (
    author_tag, canonical_url, day, load_dataset, pending_followups, read_config, require, require_pilot_path,
)
from .publish import END, START, category_labels, rankings, render, sensitivity_report
from .score import possible_links, stale_reports


def score_threshold(raw):
    try:
        score = Decimal(raw)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("score must be a number from 0 to 100") from error
    if not score.is_finite() or not 0 <= score <= 100:
        raise argparse.ArgumentTypeError("score must be a number from 0 to 100")
    return score


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=Path.cwd(), help="repository or local research workspace")
    commands = cli.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="inspect previous coverage before a new search")
    search.add_argument("--country", required=True)
    search.add_argument("--url", type=canonical_url)
    recheck = commands.add_parser("recheck", help="plan rechecks from the queue or by visit date in UTC")
    recheck.add_argument("--country", required=True)
    recheck.add_argument("--from", dest="start", type=day)
    recheck.add_argument("--through", type=day)
    recheck.add_argument("--pending", action="store_true", help="plan only unresolved source checks")
    recheck.add_argument("--url", type=canonical_url)
    for command in (search, recheck):
        command.add_argument("--entity", metavar="ID", help="select an existing clinic or surgeon by full ID")
        command.add_argument("--plan", metavar="ID", help="show only this version of the entity coverage plan")
    commands.add_parser("reconcile", help="list pending evidence, overlaps and stale supports")
    validate = commands.add_parser("validate", help="validate all research inputs")
    validate.add_argument("--candidate", type=Path, help="check one additional JSON package without saving it")
    pilot = commands.add_parser("init-pilot", help="create an empty local pilot workspace outside Git")
    pilot.add_argument("directory", type=Path)
    commands.add_parser("export-rankings", help="export aggregate results from a local pilot")
    build = commands.add_parser("build", help="publish Markdown locally from validated inputs")
    build.add_argument("--check", action="store_true", help="verify generated files without writing")
    report = commands.add_parser("report", help="preview filtered results for the current stage")
    report.add_argument("--country")
    report.add_argument("--tag", action="append", default=[])
    report_view = report.add_mutually_exclusive_group()
    report_view.add_argument("--min-score", type=score_threshold, help="keep outcome rows at or above this published score")
    report_view.add_argument("--sensitivity", action="store_true", help="compare weight and author linkage effects")
    commands.add_parser("author-tag", help="compute the stable tag for a public pseudonym read from stdin")
    url = commands.add_parser("url", help="normalize the resource URL while keeping locators separate")
    url.add_argument("value", type=canonical_url)
    captions = commands.add_parser("captions", help="parse a local, authorized VTT/SRT file to timed JSON")
    captions.add_argument("file", type=Path)
    captions.add_argument("--from", dest="start", type=int, default=0)
    captions.add_argument("--through", type=int)
    return cli


def coverage_plan(data, args, entity_refs=None):
    pending = pending_followups(data) if getattr(args, "pending", False) else None
    refs = pending if pending is not None else data.visits
    matches = []
    for ref in refs:
        visit = data.visits[ref]
        run = data.runs[ref.split(":")[0]]
        if (run["scope"]["country"] != args.country or (args.url and visit["url"] != args.url)
                or (entity_refs is not None and ref not in entity_refs)):
            continue
        if args.command == "recheck" and pending is None and not (args.start <= day(visit["at"][:10]) <= args.through):
            continue
        matches.append(ref)
    visits = []
    for ref in latest_visits(data, matches):
        match = {"ref": ref, **data.visits[ref]}
        if pending is not None:
            match["followup_reason"] = pending[ref]
        visits.append(match)
    return visits


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def init_pilot(source, directory):
    require_pilot_path(directory)
    config_path = source / "data/methodology.json"
    methodology = source / "methodology"
    require(methodology.is_dir(), "init-pilot needs a source directory containing the methodology")
    read_config(config_path)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["stage"] = "pilot"
    directory.mkdir(mode=0o700)
    (directory / "data/runs").mkdir(parents=True)
    (directory / "data/entity-plans").mkdir()
    (directory / "checkpoints").mkdir()
    (directory / "data/methodology.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    copytree(methodology, directory / "methodology")
    (directory / "README.md").write_text(f"# Локальный пилот\n\n{START}\n{END}\n", encoding="utf-8")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "init-pilot":
            init_pilot(args.root, args.directory)
            print(args.directory.resolve())
            return 0
        if args.command == "author-tag":
            print(author_tag(sys.stdin.readline().strip()))
            return 0
        if args.command == "url":
            print(args.value)
            return 0
        if args.command == "captions":
            require(args.start >= 0 and (args.through is None or args.through > args.start),
                    "invalid caption window")
            show([asdict(cue) for cue in read_captions(args.file)
                  if cue.end_ms > args.start * 1000 and
                  (args.through is None or cue.start_ms < args.through * 1000)])
            return 0

        root = args.root
        candidate = args.candidate if args.command == "validate" else None
        data = load_dataset(root / "data/methodology.json", root / "data/runs", candidate=candidate)
        snapshot = None
        scorecards = None
        if args.command in {"validate", "build", "report"}:
            snapshot = read_rankings(root / "data/rankings.json", data.config)
            if snapshot is not None:
                scorecards = read_scorecards(root / "data/scorecards.json", snapshot, data.config)
        if args.command == "export-rankings":
            show(export_rankings(data))
            return 0
        if getattr(args, "country", None):
            require(args.country in data.config["countries"], f"unknown country: {args.country}")
        if args.command in {"search", "recheck"}:
            if args.command == "recheck":
                if args.pending:
                    require(args.start is None and args.through is None, "--pending and a date window are exclusive")
                else:
                    require(args.start is not None and args.through is not None,
                            "recheck requires --pending or both --from and --through")
                    require(args.start <= args.through, "recheck window is reversed")
            require(args.plan is None or args.entity is not None, "--plan requires --entity")
            summary, refs = {}, None
            if args.entity is not None:
                summary, refs = entity_history(data, args.entity, args.country, args.plan)
            show({
                "stage": data.config["stage"],
                "instructions": f"methodology/modes/{args.command}.md",
                "visits": coverage_plan(data, args, refs),
                **summary,
            })
        elif args.command == "reconcile":
            cases = data.active_cases()
            assigned = {ref for case in cases.values() for ref in case["reports"]}
            assigned.update(alert["source"] for alert in data.alerts.values())
            show({
                "stage": data.config["stage"],
                "instructions": "methodology/modes/reconcile.md",
                "pending_reports": sorted(data.reports.keys() - assigned),
                "case_statuses": dict(Counter(case["status"] for case in cases.values())),
                "held_cases": sorted(ref for ref, case in cases.items() if case["status"] == "hold"),
                "stale_reports": sorted(stale_reports(data)),
                "active_entity_links": [
                    {"from": ref, "into": edge.target, "run": edge.run_id}
                    for ref, edge in sorted(data.entity_links.items())
                ],
                **possible_links(data),
            })
        elif args.command == "validate":
            prefix = "Valid snapshot with candidate" if candidate is not None else "Valid"
            print(f"{prefix}: {len(data.runs)} runs, {len(data.reports)} reports, "
                  f"{len(data.active_cases())} active cases")
        elif args.command == "build":
            changed = render(data, root, args.check, snapshot, scorecards)
            print(", ".join(changed) if changed else "Generated files are current")
        elif args.command == "report":
            require("all" not in args.tag and set(args.tag) <= category_labels(data.config).keys(),
                    "unknown category tag")
            tags = tuple(dict.fromkeys(args.tag))
            if args.sensitivity:
                print(sensitivity_report(data, args.country, tags))
            else:
                print(rankings(data, args.country, tags, args.min_score, snapshot))
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
