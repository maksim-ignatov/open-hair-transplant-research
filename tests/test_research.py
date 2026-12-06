import json
from decimal import Decimal
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from fixtures import RECHECK, REPO, REVIEW, SEARCH, SECOND_SEARCH, batch, decision, populate, report, write_json
from research.model import Invalid, author_tag, canonical_url, load_dataset
from research.score import aggregate_score, independent_groups, outcomes, report_weight, summarize
from research.aggregate import export_rankings, validate_rankings


class ResearchTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        populate(self.root)
        self.config = self.root / "data/methodology.json"
        self.runs = self.root / "data/runs"

    def cli(self, *args, logs=None, check=True, root=None):
        result = subprocess.run(
            [sys.executable, "-m", "research", "--root", str(root or self.root), *args],
            cwd=REPO, capture_output=True, text=True, input=logs,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def get(self, identifier):
        return json.loads((self.runs / f"{identifier}.json").read_text(encoding="utf-8"))

    def test_preliminary_early_result_and_mature_priority(self):
        data = load_dataset(self.config, self.runs)
        for ref, case in data.active_cases().items():
            if ref != f"{REVIEW}:one":
                case["status"] = "hold"
        report = data.reports[f"{SEARCH}:one"]
        report["followup_months"] = 8
        early = export_rankings(data)
        self.assertEqual(len(early["subjects"]), 2)
        for row in early["subjects"]:
            self.assertEqual(row["followup"], "early")
            self.assertEqual(row["baseline"]["groups"], 1)
            self.assertIsNone(row["strict"])
        report["followup_months"] = 14
        data.cases[f"{REVIEW}:two"]["status"] = "accepted"
        data.reports[f"{SEARCH}:two"]["followup_months"] = 8
        mature = export_rankings(data)
        self.assertTrue(all(row["followup"] == "mature" for row in mature["subjects"]))
        self.assertTrue(all(row["baseline"]["groups"] == 1 for row in mature["subjects"]))
        data.cases[f"{REVIEW}:two"]["status"] = "hold"
        report["followup_months"] = 5
        self.assertEqual(export_rankings(data)["subjects"], [])
        early["subjects"][0]["strict"] = early["subjects"][0]["baseline"]
        with self.assertRaises(Invalid):
            validate_rankings(early, data.config)

        positive = aggregate_score(data.config, 1, Decimal("0.35"), Decimal("0.35"))
        negative = aggregate_score(data.config, 1, Decimal("0.35"), Decimal("-0.35"))
        self.assertEqual(positive + negative, Decimal("100"))
        self.assertIsNone(aggregate_score(data.config, 1, Decimal("0.35"), Decimal("0.35"), strict=True))

    def put(self, run):
        write_json(self.runs / f"{run['id']}.json", run)

    def score(self, profile="baseline", entity="clinic", category="all"):
        data = load_dataset(self.config, self.runs)
        row = ("TR", category, f"{SEARCH}:{entity}", "result")
        return summarize(data, outcomes(data).get(row, []), profile)

    def recheck(self, verdict, number=1):
        run = batch(RECHECK, "recheck", {"from": "2026-12-01", "through": "2026-12-02"})
        prior = self.get(SEARCH)["visits"][number - 1]
        run["visits"] = [{
            **prior, "id": "checked", "at": run["provenance"]["started_at"],
            "previous": f"{SEARCH}:{prior['id']}", "verdict": verdict,
            "status": "gone" if verdict == "unavailable" else "read",
        }]
        return run

    def test_four_modes_and_repeatable_publication(self):
        search = json.loads(self.cli("search", "--country", "TR", "--url",
                                    "https://forum1.example/thread/17?utm_source=feed").stdout)
        self.assertEqual([visit["ref"] for visit in search["visits"]], [f"{SECOND_SEARCH}:repeat"])
        recheck = json.loads(self.cli("recheck", "--country", "TR", "--from", "2026-12-01",
                                     "--through", "2026-12-01").stdout)
        self.assertEqual(len(recheck["visits"]), 4)
        reconcile = json.loads(self.cli("reconcile").stdout)
        self.assertEqual(reconcile["pending_reports"], [])
        self.assertEqual(reconcile["same_source"], [[f"{SEARCH}:one", f"{SECOND_SEARCH}:repeat"]])
        self.assertEqual(len(reconcile["cross_platform_handle"]), 1)

        self.assertIn("3 active cases", self.cli("validate").stdout)
        self.assertNotEqual(self.cli("build", "--check", check=False).returncode, 0)
        self.cli("build")
        output = (self.root / "README.md").read_text()
        self.assertIn("60.0", output)
        self.assertIn("Клиники", output)
        self.assertIn("Хирурги", output)
        self.assertEqual(self.cli("build", "--check").stdout.strip(), "Generated files are current")
        self.assertIn("fixture-owner", (self.root / "COVERAGE.md").read_text())
        self.assertIn("1400 EUR · 2024-01-15 · 2200 графтов", (self.root / "EVIDENCE.md").read_text())
        self.assertIn("Официальное ограничение", (self.root / "RISKS.md").read_text())
        self.assertIn("Выбранные признаки",
                      self.cli("report", "--country", "TR", "--tag", "area:hairline", "--tag", "goal:primary").stdout)
        self.assertIn("60.0", self.cli("report", "--country", "TR", "--tag", "donor:unknown").stdout)

    def test_public_rankings_export_and_build_without_patient_packages(self):
        exported = self.cli("export-rankings").stdout
        snapshot = json.loads(exported)
        self.assertEqual({row["kind"] for row in snapshot["subjects"]}, {"clinic", "surgeon"})
        self.assertNotIn("forum", exported)
        self.assertNotIn("#post-", exported)

        with TemporaryDirectory() as directory:
            public = Path(directory)
            (public / "data/runs").mkdir(parents=True)
            config = json.loads(self.config.read_text())
            config["stage"] = "ratings"
            write_json(public / "data/methodology.json", config)
            ranking_path = public / "data/rankings.json"
            write_json(ranking_path, snapshot)
            dataset = load_dataset(self.config, self.runs)
            cards = []
            contributions = outcomes(dataset)
            for row in snapshot["subjects"]:
                entity = next(ref for ref, subject in dataset.entities.items()
                              if subject["name"] == row["name"] and subject["kind"] == row["kind"])
                cohort = contributions[row["country"], "all", entity, "result"]
                weighted = {
                    contribution: max(report_weight(dataset, ref, dataset.config["weights"]["baseline"])
                                       for ref in contribution.reports)
                    for contribution in cohort
                }
                group_rows = []
                for group in independent_groups(dataset, list(weighted)):
                    directions = {contribution.direction for contribution in group}
                    direction = directions.pop() if len(directions) == 1 else "mixed"
                    weight = max(weighted[contribution] for contribution in group)
                    group_rows.append({"direction": direction, "weight": format(weight, "f")})
                card_id = f"fixture-{row['kind']}-{len(cards)}"
                for group_index, group in enumerate(group_rows, 1):
                    group["audit"] = {
                            "id": f"{card_id}-group-{group_index}",
                            "finding": "A synthetic author reports a follow-up.",
                            "interpretation": "The synthetic report supports the recorded direction.",
                            "weight_class": "patient_followup",
                            "limitations": "This fixture contains no real source.",
                            "sources": [{"label": "Synthetic source", "url": "https://example.org/diary"}],
                            "source_status": "Synthetic source for testing.",
                        }
                cards.append({**{key: row[key] for key in ("country", "kind", "name", "city")},
                              "id": card_id, "groups": group_rows})
            clinic = next(card for card in cards if card["kind"] == "clinic")
            clinic["unscored"] = [{
                "finding": "A synthetic patient reports a problem.",
                "reason": "The follow-up date needs review.",
                "source_label": "Synthetic observation",
                "source_url": "https://example.org/pending",
            }]
            write_json(public / "data/scorecards.json", {"schema": 1, "subjects": cards})
            (public / "README.md").write_text("<!-- research:begin -->\n<!-- research:end -->\n")
            self.cli("validate", root=public)
            self.cli("build", root=public)
            readme = (public / "README.md").read_text()
            self.assertIn("### Топ по сообщаемому результату", readme)
            self.assertIn("| 🏆 | Название | Баллы | Строгий сценарий | Покрытие · группы / вес |", readme)
            self.assertNotIn("### Покрытие по странам", readme)
            self.assertNotIn("### Каталог клиник", readme)
            self.assertNotIn("### Карточки опубликованных случаев", readme)
            self.assertIn("### Покрытие по странам", self.cli("report", root=public).stdout)
            self.assertIn("[Вымышленная клиника (Вымышленный город)](<research/scorecards/fixture-clinic-0.md>)",
                          readme)
            self.assertIn("[Вымышленный хирург](<research/scorecards/fixture-surgeon-1.md>)", readme)
            self.assertIn("| 1 | [Вымышленная клиника (Вымышленный город)]", readme)
            self.assertIn("| 1 | [Вымышленный хирург]", readme)
            self.assertIn("| 60.0 | — | [3 · 3.0](<research/scorecards/fixture-clinic-0.md>) |", readme)
            self.assertIn("это не доля всех пациентов и не полнота поиска", readme)
            self.assertIn("ранние результаты этой клиники или хирурга, включая отрицательные", readme)
            self.assertIn("research/scorecards/fixture-clinic-0.md", readme)
            scorecard = (public / "research/scorecards/fixture-clinic-0.md").read_text()
            self.assertIn("[Группа 1](<../group-audits/fixture-clinic-0-group-1.md>)", scorecard)
            self.assertIn("Другие сообщения на проверке", scorecard)
            self.assertIn("[Synthetic observation](<https://example.org/pending>)", scorecard)
            self.assertIn("пока не включены в балл и число групп", scorecard)
            audit = (public / "research/group-audits/fixture-clinic-0-group-1.md").read_text()
            self.assertIn("The synthetic report supports the recorded direction.", audit)
            for card in cards:
                if card["kind"] == "clinic":
                    generated = (public / "research/scorecards" / f"{card['id']}.md").read_text()
                    for group_index, group in enumerate(card["groups"], 1):
                        self.assertIn(
                            f"[Группа {group_index}](<../group-audits/{group['audit']['id']}.md>)",
                            generated,
                        )
            self.cli("build", "--check", root=public)
            scorecards_path = public / "data/scorecards.json"
            valid_cards = json.loads(scorecards_path.read_text())
            unsafe_cards = json.loads(scorecards_path.read_text())
            unsafe_cards["subjects"][0]["groups"][0]["audit"]["finding"] = (
                "See https://private.example/diary for source."
            )
            write_json(scorecards_path, unsafe_cards)
            self.assertIn("must not contain links", self.cli("validate", check=False, root=public).stderr)
            write_json(scorecards_path, valid_cards)
            invalid_source = json.loads(scorecards_path.read_text())
            invalid_source["subjects"][0]["unscored"][0]["source_url"] = "not-a-url"
            write_json(scorecards_path, invalid_source)
            self.assertIn("expected an HTTP(S) URL", self.cli("validate", check=False, root=public).stderr)
            write_json(scorecards_path, valid_cards)
            missing_audit = json.loads(scorecards_path.read_text())
            del missing_audit["subjects"][0]["groups"][1]["audit"]
            write_json(scorecards_path, missing_audit)
            self.assertIn("every group needs a linked public audit",
                          self.cli("validate", check=False, root=public).stderr)
            write_json(scorecards_path, valid_cards)
            changed_cards = json.loads(scorecards_path.read_text())
            changed_cards["subjects"][0]["groups"][0]["weight"] = "0.01"
            write_json(scorecards_path, changed_cards)
            self.assertIn("scorecard weights differ", self.cli("validate", check=False, root=public).stderr)
            write_json(scorecards_path, valid_cards)
            snapshot["subjects"][0]["source"] = "https://private.example/case"
            write_json(ranking_path, snapshot)
            self.assertIn("unknown fields", self.cli("validate", check=False, root=public).stderr)

    def test_clinic_catalog_keeps_sparse_clinics_visible_and_counts_distinct_evidence(self):
        first = self.get(SEARCH)
        clinic = first["entities"][0]
        first["entities"].extend([
            {**clinic, "id": "small", "name": "Небольшая клиника"},
            {**clinic, "id": "old", "name": "Старое название"},
            {**clinic, "id": "unsearched", "name": "Клиника без наблюдений"},
        ])
        first["visits"].append({
            **first["visits"][0], "id": "lead", "url": "https://lead.example/thread", "status": "partial",
        })
        lead = report("lead", first, "lead", "lead-forum", "d" * 64)
        lead["targets"] = [{"entity": f"{SEARCH}:old", "role": "mentioned"}]
        first["reports"].append(lead)
        first["followups"] = [{"visit": f"{SEARCH}:lead", "reason": "Confirm the clinic involved."}]
        self.put(first)

        review = self.get(REVIEW)
        review["entity_links"] = [
            {"from": f"{SEARCH}:old", "into": f"{SEARCH}:small", "reason": "Same fictional clinic."},
        ]
        review["cases"].append(decision("lead", [f"{SEARCH}:lead"], "mixed", {
            "status": "hold", "conclusions": [],
        }))
        self.put(review)

        plan_dir = self.runs.parent / "entity-plans"
        plan_dir.mkdir()
        write_json(plan_dir / "new-clinic-v1.json", {
            "id": "new-clinic-v1", "entity": f"{SEARCH}:unsearched", "country": "TR",
            "from": "2024-12-01", "through": "2026-11-30",
            "queries": [{"resource": "Imaginary forum", "text": "new clinic", "language": "tr",
                         "sort": "new", "scenario": "goal:primary", "depth": 1}],
        })

        self.cli("build")
        readme = (self.root / "README.md").read_text()
        self.assertIn("### Каталог клиник", readme)
        self.assertIn("| 🇹🇷 | Вымышленная клиника (Вымышленный город) | 4 | 3 | 0 |", readme)
        self.assertIn("| 🇹🇷 | Небольшая клиника (Вымышленный город) | 1 | 0 | 1 | lead.example | — | 2026-12-01 | 1 |",
                      readme)
        self.assertIn("| 🇹🇷 | Клиника без наблюдений (Вымышленный город) | 0 | 0 | 0 | — | "
                      "[new-clinic-v1 · 0/1](<data/entity-plans/new-clinic-v1.json>) | — | 0 |", readme)
        self.assertNotIn("Старое название", readme)
        self.assertIn("Небольшая клиника", self.cli("report", "--country", "TR").stdout)
        self.assertNotIn("Каталог клиник", self.cli("report", "--country", "RU").stdout)
        self.assertNotIn("Каталог клиник", self.cli("report", "--min-score", "60").stdout)
        self.cli("build", "--check")

    def test_entity_search_links_legacy_reports_and_filters_by_operation_country(self):
        entity = f"{SEARCH}:surgeon"
        args = ("--entity", entity)
        legacy = json.loads(self.cli("search", "--country", "TR", *args).stdout)
        self.assertEqual(legacy["entity"]["resolved_id"], entity)
        self.assertEqual(len(legacy["report_refs"]), 4)
        self.assertEqual(len(legacy["visits"]), 3)
        self.assertEqual(legacy["queries"], [])
        self.assertEqual(legacy["plans"], [])
        self.assertEqual(legacy["independent_operations"], 3)
        self.assertIsNone(legacy["last_rechecked_at"])

        ru = self.screening()
        ru["followups"] = [{"visit": f"{ru['id']}:thread", "reason": "Check operator attribution."}]
        observation = report("ru", ru, "thread", "forum-ru", "d" * 64)
        observation.update(language="ru", targets=[{"entity": entity, "role": "operator"}])
        ru["reports"] = [observation]
        self.put(ru)
        history = json.loads(self.cli("search", "--country", "RU", *args).stdout)
        self.assertEqual(history["report_refs"], [f"{ru['id']}:ru"])
        self.assertEqual([query["run"] for query in history["queries"]], [ru["id"]])
        self.assertIsNone(history["queries"][0]["entity"])
        self.assertEqual(history["plans"], [])
        self.assertEqual(history["independent_operations"], 0)
        pending = json.loads(self.cli("recheck", "--country", "RU", "--pending", *args).stdout)
        self.assertEqual([visit["ref"] for visit in pending["visits"]], [f"{ru['id']}:thread"])
        dated = json.loads(self.cli("recheck", "--country", "TR", *args,
                                    "--from", "2026-12-01", "--through", "2026-12-04").stdout)
        self.assertNotIn(f"{ru['id']}:thread", {visit["ref"] for visit in dated["visits"]})
        self.assertEqual(len(dated["visits"]), 3)

    def test_entity_search_rejects_unknown_id_and_wrong_clinic_country(self):
        unknown = self.cli("search", "--country", "TR", "--entity", "missing", check=False)
        self.assertIn("unknown entity: missing", unknown.stderr)
        wrong_country = self.cli("recheck", "--country", "RU", "--pending",
                                 "--entity", f"{SEARCH}:clinic", check=False)
        self.assertIn("outside RU", wrong_country.stderr)

    def test_entity_plan_from_merged_id_to_local_summary(self):
        original = f"{SEARCH}:surgeon"
        current = f"{SEARCH}:canonical"
        first = self.get(SEARCH)
        first["entities"].append({**first["entities"][1], "id": "canonical"})
        self.put(first)
        merge = batch("2026-12-04-merge-entity", "reconcile")
        merge["entity_links"] = [{"from": original, "into": current, "reason": "Same fictional person."}]
        self.put(merge)
        review = self.get(REVIEW)
        for case in review["cases"][:2]:
            case["dependencies"] = ["shared-fictional-source"]
        self.put(review)

        legacy = self.screening("2026-12-04-structured-history")
        legacy["scope"].update(country="TR", focus="broad search")
        observation = report("legacy", legacy, "thread", "synthetic", "d" * 64)
        observation["language"] = "ru"
        legacy["reports"] = [observation]
        self.put(legacy)

        run = self.screening("2026-12-05-target-search")
        scope = run["scope"]
        scope.update(country="TR", entity=original)
        query = run["queries"][0]
        planned = {key: query[key] for key in ("resource", "text", "language", "sort", "scenario")}
        plan = {
            "id": "target-v1", "entity": current, "country": "TR", "from": scope["from"], "through": scope["through"],
            "queries": [
                {**planned, "depth": 3},
                {**planned, "text": "empty search", "depth": 1},
                {**planned, "resource": "Blocked forum", "depth": 1},
                {**planned, "resource": "Another forum", "depth": 1},
            ],
        }
        plans = self.runs.parent / "entity-plans"
        plans.mkdir()
        plan_path = plans / "target-v1.json"
        write_json(plan_path, plan)
        args = ("--country", "TR", "--entity", original, "--plan", plan["id"])
        before = json.loads(self.cli("search", *args).stdout)
        self.assertEqual(before["entity"]["requested_id"], original)
        self.assertEqual(before["entity"]["resolved_id"], current)
        self.assertEqual(len(before["report_refs"]), 5)
        self.assertEqual([query["run"] for query in before["queries"]], [legacy["id"]])
        version = before["plans"][0]
        self.assertEqual(version["remaining_queries"], 4)
        self.assertIsNone(version["last_checked_at"])
        self.assertEqual(version["queries"][0]["remaining_ranks"], [1, 2, 3])

        scope.update(plan=plan["id"], plan_digest=version["digest"])
        run["queries"].extend(
            {**params, "depth": 0, "at": query["at"], "positions": [], "status": status}
            for params, status in zip(plan["queries"][1:3], ("empty", "blocked"))
        )
        previous = f"{run['id']}:thread"
        run["followups"] = [{"visit": previous, "reason": "Check the original post."}]
        checkpoint = self.root / f"{run['id']}.json"
        write_json(checkpoint, run)
        self.cli("validate", "--candidate", str(checkpoint))
        self.put(run)

        search = json.loads(self.cli("search", *args).stdout)
        self.assertEqual({item["entity"] for item in search["queries"] if item["run"] == run["id"]}, {original})
        version = search["plans"][0]
        self.assertEqual(version["checked_queries"], 1)
        self.assertEqual(version["remaining_queries"], 3)
        self.assertEqual([item["status"] for item in version["queries"]], ["partial", "checked", "blocked", "pending"])
        self.assertEqual(version["queries"][0]["remaining_ranks"], [2, 3])
        self.assertEqual(version["unavailable_visits"][0]["ref"], previous)
        self.assertEqual(version["last_checked_at"], query["at"])
        selected = json.loads(self.cli("recheck", *args, "--pending").stdout)["visits"]
        self.assertEqual([visit["ref"] for visit in selected], [previous])

        followup = batch("2026-12-06-target-recheck", "recheck", {
            "entity": original, "from": "2026-12-05", "through": "2026-12-05",
        })
        followup["visits"] = [{
            **run["visits"][0], "id": "restored", "at": followup["provenance"]["started_at"],
            "status": "read", "previous": previous, "verdict": "access_restored",
        }]
        del followup["visits"][0]["recorded_at"]
        self.put(followup)

        continued = self.screening("2026-12-07-target-continuation")
        continued["scope"] = {**scope, "entity": current, "focus": "continuation"}
        rank = {**query["positions"][0], "rank": 2, "visit": None, "outcome": "skipped"}
        continued["queries"][0]["positions"] = [rank]
        continued["queries"][0]["exhausted"] = True
        continued["visits"] = []
        continued["progress"]["examined"]["goal:primary"] = 2
        self.put(continued)
        self.cli("validate")
        self.cli("build")
        self.cli("build", "--check")
        summary = json.loads(self.cli("recheck", *args, "--pending").stdout)
        self.assertEqual(summary["visits"], [])
        self.assertEqual(summary["open_followups"], [])
        self.assertEqual(summary["last_rechecked_at"], followup["visits"][0]["at"])
        self.assertEqual(summary["independent_operations"], 2)
        self.assertEqual(summary["plans"][0]["unavailable_visits"], [])
        self.assertEqual(summary["plans"][0]["checked_queries"], 2)
        self.assertEqual(summary["plans"][0]["queries"][0]["checked_ranks"], [1, 2])
        self.assertEqual(summary["plans"][0]["queries"][0]["remaining_ranks"], [])
        self.assertEqual(summary["plans"][0]["last_checked_at"], continued["queries"][0]["at"])

        write_json(plans / "target-v2.json", {**plan, "id": "target-v2"})
        versions = json.loads(self.cli("search", "--country", "TR", "--entity", current).stdout)["plans"]
        self.assertEqual([(item["id"], item["checked_queries"]) for item in versions],
                         [("target-v1", 2), ("target-v2", 0)])

        plan["queries"][3]["depth"] = 2
        write_json(plan_path, plan)
        changed = self.cli("validate", check=False)
        self.assertIn("entity plan digest disagrees", changed.stderr)

    def screening(self, identifier="2026-12-04-ru-02-interrupted"):
        run = batch(identifier, "search", {
            "country": "RU", "languages": ["ru"], "focus": "RU-02",
            "from": "2024-12-01", "through": "2026-11-30",
        })
        run["provenance"]["workspace"] = "clean"
        stamp = run["provenance"]["started_at"]
        url = "https://forum-ru.example/thread"
        run["queries"] = [{
            "resource": "Synthetic forum", "text": "primary case", "language": "ru",
            "sort": "new", "at": stamp, "depth": 1, "status": "read",
            "scenario": "goal:primary", "positions": [{
                "rank": 1, "url": url, "outcome": "partial",
                "visit": f"{identifier}:thread", "reason": "The original post is unavailable.",
            }],
        }]
        run["visits"] = [{
            "id": "thread", "url": url, "at": stamp, "recorded_at": stamp,
            "status": "partial", "coverage": "posts 1–10", "note": "Synthetic segment.",
        }]
        run["progress"] = {
            "status": "partial", "reason": "Остановка по команде пользователя.",
            "next": "Продолжить с posts 11–20.", "examined": {"goal:primary": 1, "goal:repair": 0},
        }
        return run

    def test_partial_checkpoint_is_checked_before_it_appears_in_coverage(self):
        run = self.screening()
        path = self.root / "checkpoints" / f"{run['id']}.json"
        path.parent.mkdir()
        write_json(path, run)

        # Candidate validation reads the same inputs without adding a completed run.
        preview = self.cli("validate", "--candidate", str(path)).stdout
        self.assertIn("Valid snapshot with candidate: 4 runs", preview)
        self.assertTrue(path.exists())
        destination = self.runs / path.name
        self.assertFalse(destination.exists())
        self.assertEqual(json.loads(self.cli("search", "--country", "RU").stdout)["visits"], [])

        path.replace(destination)
        self.cli("build")
        coverage = (self.root / "COVERAGE.md").read_text()
        self.assertIn("Частичный проход", coverage)
        self.assertIn("Продолжить с posts 11–20.", coverage)
        self.assertIn("Первичная операция · 1", coverage)
        self.assertIn("Исправление предыдущей операции · 0", coverage)
        write_json(path, run)
        collision = self.cli("validate", "--candidate", str(path), check=False)
        self.assertNotEqual(collision.returncode, 0)
        self.assertIn("candidate run already exists", collision.stderr)

    def test_candidate_rejects_unsubstantiated_screening_and_impossible_cursor(self):
        run = self.screening()
        path = self.root / f"{run['id']}.json"
        query = run["queries"][0]
        position = query["positions"][0]
        progress = run["progress"]
        for record, field, bad_value, error in (
            (progress, "status", "complete", "complete screening cannot have a next step"),
            (progress, "examined", {"goal:primary": 20, "goal:repair": 0}, "screening counts disagree"),
            (query, "depth", 20, "query depth disagrees with its positions"),
            (position, "url", "https://forum-ru.example/another", "position and visit disagree"),
            (position, "outcome", "read", "position and visit disagree"),
            (run["visits"][0], "recorded_at", "2026-12-04T10:59:59Z", "recorded before it was observed"),
            (run["provenance"], "workspace", "modified", "screening requires a clean workspace"),
        ):
            with self.subTest(field=field, bad_value=bad_value):
                original = record[field]
                record[field] = bad_value
                write_json(path, run)
                result = self.cli("validate", "--candidate", str(path), check=False)
                record[field] = original
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
        query["depth"] = 2
        query["positions"].append(position)
        write_json(path, run)
        self.assertIn("duplicate result rank", self.cli("validate", "--candidate", str(path), check=False).stderr)
        del query["positions"], query["scenario"]
        write_json(path, run)
        result = self.cli("validate", "--candidate", str(path), check=False)
        self.assertIn("search candidate requires result positions", result.stderr)

    def test_screening_counts_include_saved_packages_of_the_same_assignment(self):
        first = self.screening()
        self.put(first)
        second = self.screening("2026-12-05-ru-02-resumed")
        path = self.root / f"{second['id']}.json"
        write_json(path, second)
        self.assertIn("screening counts disagree", self.cli("validate", "--candidate", str(path), check=False).stderr)
        second["progress"]["examined"]["goal:primary"] = 2
        write_json(path, second)
        self.cli("validate", "--candidate", str(path))

    def test_pending_followup_survives_unavailable_recheck_and_closes_after_read(self):
        first = self.screening()
        first["progress"].update(status="complete", next=None)
        ref = f"{first['id']}:thread"
        self.put(first)
        audit = batch("2026-12-05-ru-audit", "reconcile", first["scope"])
        audit["followups"] = [{"visit": ref, "reason": "Find the original post."}]
        self.put(audit)
        args = ("recheck", "--country", "RU", "--pending")
        self.assertEqual(json.loads(self.cli(*args).stdout)["visits"][0]["ref"], ref)
        self.cli("build")
        self.assertIn("Find the original post.", (self.root / "COVERAGE.md").read_text())
        recheck_scope = {"country": "RU", "languages": ["ru"], "from": "2026-12-04", "through": "2026-12-05"}
        unavailable = batch("2026-12-05-ru-recheck", "recheck", recheck_scope)
        stamp = unavailable["provenance"]["started_at"]
        unavailable["visits"] = [{
            **first["visits"][0], "at": stamp, "recorded_at": stamp, "status": "blocked",
            "previous": ref, "verdict": "unavailable",
        }]
        self.put(unavailable)
        ref = f"{unavailable['id']}:thread"
        self.assertEqual(json.loads(self.cli(*args).stdout)["visits"][0]["ref"], ref)
        success = batch("2026-12-06-ru-recheck", "recheck", recheck_scope)
        stamp = success["provenance"]["started_at"]
        success["visits"] = [{
            **unavailable["visits"][0], "at": stamp, "recorded_at": stamp, "status": "read",
            "previous": ref, "verdict": "access_restored",
        }]
        success["entities"] = [{
            "id": "clinic", "kind": "clinic", "name": "Imaginary clinic", "aliases": [],
            "country": "RU", "city": "Imaginary city",
        }]
        source = report("original", success, "thread", "forum-ru", "a" * 64)
        source.update(language="ru", targets=[{"entity": f"{success['id']}:clinic", "role": "facility"}])
        success["reports"] = [source]
        self.put(success)
        self.assertEqual(json.loads(self.cli(*args).stdout)["visits"], [])
        self.assertIn(f"{success['id']}:original", json.loads(self.cli("reconcile").stdout)["pending_reports"])

    def test_repeats_and_reweighting(self):
        signal = self.score()
        self.assertEqual((signal.positive, signal.negative, signal.score), (2, 1, 60))
        self.assertEqual(self.score(entity="surgeon"), signal)
        self.assertEqual(self.score("strict").count, 2)
        self.assertIsNone(self.score("strict").score)

        config = json.loads(self.config.read_text())
        config["source_multipliers"]["forum1.example"] = 0.25
        write_json(self.config, config)
        self.assertEqual(str(round(self.score().score, 1)), "52.9")
        config["source_multipliers"].clear()
        config["weights"]["baseline"]["documented_patient_case"] = 0.5
        write_json(self.config, config)
        self.assertEqual(str(round(self.score().score, 1)), "57.1")
        for profile in config["weights"].values():
            profile["documented_patient_case"] = 0
        write_json(self.config, config)
        self.assertEqual(self.score().count, 0)
        self.assertIsNone(self.score().score)

    def test_sensitivity_compares_weights_and_author_linkage_independently(self):
        source = self.get(SEARCH)
        source["reports"][1]["basis"] = "patient_followup"
        self.put(source)

        result = self.cli("report", "--sensitivity", "--country", "TR", "--tag", "area:hairline").stdout
        self.assertIn("Порог балла · от 1 групп и веса 0.15", result)
        self.assertIn("Передняя линия", result)
        self.assertIn("| 57.0 · 3 / 2.65 | 54.0 (-3.0) · 3 / 2.35 | "
                      "50.0 (-7.0) · 2 / 2.00 | — ↓ снят · 2 / 2.00 |", result)
        self.assertEqual(result.count("Сообщаемый результат"), 2)
        self.assertNotIn("Вымышленная клиника", self.cli("report", "--sensitivity", "--country", "RU").stdout)

        config = json.loads(self.config.read_text())
        config["stage"] = "profiles"
        write_json(self.config, config)
        rejection = self.cli("report", "--sensitivity", check=False)
        self.assertNotEqual(rejection.returncode, 0)
        self.assertIn("score sensitivity is available in pilot and ratings stages", rejection.stderr)

    def test_old_clinic_results_and_undated_cases_remain_visible_without_a_current_score(self):
        review = self.get(REVIEW)
        for case in review["cases"]:
            case["procedure_year"] = 2019
        review["cases"][1]["procedure_year"] = None
        self.put(review)
        self.put(self.recheck("same"))

        self.assertEqual(self.score().count, 0)
        self.assertIsNone(self.score().score)
        self.cli("build")
        readme = (self.root / "README.md").read_text()
        self.assertIn("| 0 | 2 | 1 |", readme)
        self.assertIn("История и случаи без года", readme)
        self.assertIn("2019, неизвестен | — · нет данных в срезе", readme)
        self.assertIn("EVIDENCE.md#case-2026-12-03-review-tr--one", readme)
        self.assertIn("год операции 2019 · история", (self.root / "EVIDENCE.md").read_text())
        self.assertNotIn("Вымышленная клиника", self.cli("report", "--country", "RU").stdout)

    def test_freshness_window_uses_the_operation_year_and_can_advance_without_a_run(self):
        review = self.get(REVIEW)
        for case in review["cases"]:
            case["procedure_year"] = 2022
        self.put(review)
        self.assertEqual(self.score().score, 60)

        config = json.loads(self.config.read_text())
        config["report_as_of"] = "2027-01-01"
        write_json(self.config, config)
        self.assertIsNone(self.score().score)
        result = self.cli("report", "--country", "TR").stdout
        self.assertIn("Срез на 2027-01-01 · UTC", result)
        self.assertIn("2022 | — · нет данных в срезе", result)

    def test_external_clinic_ranking_is_a_lead_and_cannot_support_a_score(self):
        previous_score = self.score()
        package = self.get(SEARCH)
        package["visits"].append({
            "id": "rankings", "url": "https://www.youtube.com/watch?v=Synthetic01",
            "at": package["provenance"]["started_at"], "status": "read",
            "coverage": "video 00:00–03:00", "note": "Imaginary ranking.",
        })
        lead = report("rankings", package, "rankings", "youtube", "e" * 64, locator="00:30")
        lead.update(
            basis="secondary", followup_months=None, summary="An invented author's ranking of clinics.",
            video={"from_seconds": 30, "through_seconds": 45, "track": "manual", "verified_audio": False},
        )
        for target in lead["targets"]:
            target["role"] = "mentioned"
        package["reports"].append(lead)
        self.put(package)
        self.assertEqual(self.score(), previous_score)

        review = self.get(REVIEW)
        first = review["cases"][0]
        first["reports"].append(f"{SEARCH}:rankings")
        first["conclusions"][0]["supports"].append(f"{SEARCH}:rankings")
        self.put(review)
        with self.assertRaisesRegex(Invalid, "support is ineligible for outcome scoring"):
            self.score()

    def test_same_platform_and_manual_dependence_reduce_count(self):
        source = self.get(SEARCH)
        source["reports"][1]["author"]["platform"] = "forum-one"
        self.put(source)
        self.assertEqual(self.score().count, 2)
        review = self.get(REVIEW)
        review["cases"][0]["dependencies"] = ["related-episode"]
        review["cases"][2]["dependencies"] = ["related-episode"]
        self.put(review)
        signal = self.score()
        self.assertEqual((signal.count, signal.mixed, signal.weight), (1, 1, 1))

    def test_duplicate_decision_requires_supersession(self):
        duplicate = batch("2026-12-04-duplicate", "reconcile")
        duplicate["cases"] = [decision("repeat", [f"{SECOND_SEARCH}:repeat"], "positive")]
        self.put(duplicate)
        with self.assertRaisesRegex(Invalid, "overlapping case decisions"):
            self.score()

        duplicate["cases"][0]["supersedes"] = [f"{REVIEW}:one"]
        with self.assertRaisesRegex(Invalid, "historical report references"):
            self.put(duplicate)
            self.score()
        duplicate["cases"][0]["reports"].append(f"{SEARCH}:one")
        self.put(duplicate)
        self.assertEqual(self.score().count, 3)

        concurrent = batch("2026-12-05-duplicate", "reconcile")
        concurrent["cases"] = duplicate["cases"]
        self.put(concurrent)
        with self.assertRaisesRegex(Invalid, "case already superseded"):
            self.score()

    def test_recheck_suspends_stale_support_then_new_review_restores_it(self):
        run = self.recheck("changed")
        run["reports"] = [report("replacement", run, "checked", "forum-one", "a" * 64)]
        self.put(run)
        self.assertEqual(self.score().count, 2)
        stale = json.loads(self.cli("reconcile").stdout)["stale_reports"]
        self.assertIn(f"{SEARCH}:one", stale)
        self.assertIn(f"{SECOND_SEARCH}:repeat", stale)
        self.assertNotIn(f"{RECHECK}:replacement", stale)

        correction = batch("2026-12-05-correction", "reconcile")
        correction["cases"] = [
            decision("updated", [f"{RECHECK}:replacement", f"{SEARCH}:one", f"{SECOND_SEARCH}:repeat"],
                     "mixed", {"supersedes": [f"{REVIEW}:one"]})
        ]
        self.put(correction)
        signal = self.score()
        self.assertEqual((signal.count, signal.mixed, signal.score), (3, 1, 50))

    def test_case_merge_can_be_split_without_losing_reports_or_history(self):
        first_reports = [f"{SEARCH}:one", f"{SECOND_SEARCH}:repeat"]
        second_reports = [f"{SEARCH}:two"]
        merge = batch("2026-12-04-merge-cases", "reconcile")
        merge["cases"] = [decision("merged", first_reports + second_reports, "positive",
                                   {"supersedes": [f"{REVIEW}:one", f"{REVIEW}:two"]})]
        self.put(merge)
        self.assertEqual(self.score().count, 2)

        split = batch("2026-12-05-split-cases", "reconcile")
        split["cases"] = [decision("first", first_reports[:1], "positive"),
                          decision("second", second_reports, "positive")]
        split["case_splits"] = [{
            "previous": f"{merge['id']}:merged",
            "replacements": [f"{split['id']}:first", f"{split['id']}:second"],
            "reason": "Fixture review established two separate operations.",
        }]
        self.put(split)
        with self.assertRaisesRegex(Invalid, "reassign every report"):
            self.score()

        split["cases"][0]["reports"] = first_reports
        self.put(split)
        self.assertEqual(self.score().score, 60)
        self.cli("build")
        history = (self.root / "EVIDENCE.md").read_text()
        self.assertIn('name="case-2026-12-04-merge-cases--merged"', history)
        self.assertIn("#case-2026-12-05-split-cases--first", history)
        self.assertIn("#case-2026-12-05-split-cases--second", history)

        concurrent = batch("2026-12-06-stale-split", "reconcile")
        concurrent["cases"] = split["cases"]
        concurrent["case_splits"] = split["case_splits"]
        self.put(concurrent)
        with self.assertRaisesRegex(Invalid, "case already superseded"):
            self.score()

    def test_official_record_is_required_and_stale_alert_marked_uncertain(self):
        run = self.get(REVIEW)
        run["alerts"][0]["source"] = f"{SEARCH}:one"
        self.put(run)
        with self.assertRaisesRegex(Invalid, "dated official record"):
            self.score()
        run["alerts"][0]["source"] = f"{SEARCH}:notice"
        self.put(run)
        self.put(self.recheck("unavailable", number=4))
        self.cli("build")
        self.assertIn("Статус уточняется", (self.root / "RISKS.md").read_text())

    def test_validation_rejects_draft_data_and_unproven_surgeon_role(self):
        config = json.loads(self.config.read_text())
        config["stage"] = "draft"
        write_json(self.config, config)
        self.assertIn("approve the pilot", self.cli("validate", check=False).stderr)
        config["stage"] = "pilot"
        write_json(self.config, config)
        source = self.get(SEARCH)
        source["reports"][0]["targets"][1]["role"] = "mentioned"
        self.put(source)
        self.assertIn("does not establish the required role", self.cli("validate", check=False).stderr)

    def test_entity_alias_resolves_existing_evidence(self):
        first = self.get(SEARCH)
        first["entities"].append(
            {"id": "other-name", "kind": "surgeon", "name": "Сверенное имя", "aliases": []})
        self.put(first)
        review = self.get(REVIEW)
        review["entity_links"] = [{"from": f"{SEARCH}:surgeon", "into": f"{SEARCH}:other-name",
                                   "reason": "Synthetic confirmed identity."}]
        self.put(review)
        self.assertEqual(self.score(entity="other-name").score, 60)
        self.assertEqual(self.score(entity="surgeon").count, 0)

    def test_entity_unlink_rechecks_outcomes_and_official_risks_before_publication(self):
        first = self.get(SEARCH)
        first["entities"].append({**first["entities"][0], "id": "other-clinic", "name": "Другая клиника"})
        self.put(first)
        clinic = f"{SEARCH}:clinic"
        other = f"{SEARCH}:other-clinic"
        review = self.get(REVIEW)
        review["entity_links"] = [{"from": clinic, "into": other, "reason": "Synthetic mistaken merge."}]
        review["cases"][0]["conclusions"][0]["entity"] = other
        review["alerts"][0]["entity"] = other
        self.put(review)
        self.assertEqual(self.score(entity="other-clinic").score, 60)
        active_links = json.loads(self.cli("reconcile").stdout)["active_entity_links"]
        self.assertEqual(active_links, [{"from": clinic, "into": other, "run": REVIEW}])
        self.cli("build")
        risks = self.root / "RISKS.md"
        before = risks.read_text()
        self.assertIn("Другая клиника", before)

        correction = batch("2026-12-04-unlink-clinic", "reconcile")
        correction["entity_unlinks"] = [{"from": clinic, "previous": REVIEW, "reason": "Distinct facilities."}]
        self.put(correction)
        failure = self.cli("build", check=False)
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn(f"case {REVIEW}:one needs attribution review", failure.stderr)
        self.assertEqual(risks.read_text(), before)

        replacement = review["cases"][0]
        replacement["supersedes"] = [f"{REVIEW}:one"]
        replacement["conclusions"][0]["entity"] = clinic
        correction["cases"] = [replacement]
        self.put(correction)
        with self.assertRaisesRegex(Invalid, f"alert {REVIEW}:notice needs attribution review"):
            self.score()

        correction["alert_withdrawals"] = [{"previous": f"{REVIEW}:notice", "reason": "Wrong facility."}]
        self.put(correction)
        self.assertEqual(self.score().score, 60)
        self.assertEqual(self.score(entity="other-clinic").count, 0)
        self.assertEqual(json.loads(self.cli("reconcile").stdout)["pending_reports"], [])
        self.cli("build")
        self.assertNotIn("Официальное ограничение", risks.read_text())
        self.assertIn(f"{REVIEW}:notice", risks.read_text())

        correction["alerts"] = [{**review["alerts"][0], "entity": clinic, "reason": "Source attribution corrected."}]
        self.put(correction)
        self.cli("build")
        self.assertIn("| Вымышленная клиника | TR | Официальное ограничение |", risks.read_text())
        self.assertNotIn("Другая клиника", risks.read_text())

    def test_stale_unlink_cannot_remove_a_newer_connection(self):
        source = self.get(SEARCH)
        origin = f"{SEARCH}:surgeon"
        target = f"{SEARCH}:other-name"
        source["entities"].append({"id": "other-name", "kind": "surgeon", "name": "Другой хирург", "aliases": []})
        self.put(source)

        link = {"from": origin, "into": target, "reason": "Synthetic selected identity."}
        review = self.get(REVIEW)
        review["entity_links"] = [link]
        self.put(review)
        unlink = {"from": origin, "previous": REVIEW, "reason": "Synthetic correction."}
        correction = batch("2026-12-04-replace-link", "reconcile")
        correction["entity_unlinks"] = [unlink]
        correction["entity_links"] = [link]
        self.put(correction)
        self.assertEqual(self.score(entity="other-name").score, 60)

        stale = batch("2026-12-05-stale-unlink", "reconcile")
        stale["entity_unlinks"] = [unlink]
        self.put(stale)
        with self.assertRaisesRegex(Invalid, f"entity link for {origin} no longer matches {REVIEW}"):
            self.score()

        unlink["previous"] = correction["id"]
        self.put(stale)
        self.assertEqual(self.score().score, 60)
        self.assertEqual(self.score(entity="other-name").count, 0)

    def test_pilot_workspace_initialization_and_git_boundary(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "pilot"
            incomplete = self.cli("init-pilot", str(workspace), check=False)
            self.assertIn("containing the methodology", incomplete.stderr)
            self.assertFalse(workspace.exists())
            self.cli("init-pilot", str(workspace), root=REPO)
            self.assertEqual(json.loads((workspace / "data/methodology.json").read_text())["stage"], "pilot")
            self.assertEqual(list((workspace / "data/runs").iterdir()), [])
            self.assertTrue((workspace / "checkpoints").is_dir())
            self.assertTrue((workspace / "methodology/scoring.md").is_file())
            self.assertNotEqual(self.cli("init-pilot", str(workspace), check=False, root=REPO).returncode, 0)

        # A linked Git worktree uses a file instead of a directory for this marker.
        (self.root / ".git").touch()
        error = self.cli("validate", check=False)
        self.assertIn("outside Git checkouts", error.stderr)
        error = self.cli("init-pilot", str(self.root / "pilot"), check=False)
        self.assertIn("outside Git checkouts", error.stderr)
        self.assertFalse((self.root / "pilot").exists())

    def test_public_profiles_and_ratings_are_distinct_stages(self):
        config = json.loads(self.config.read_text())
        config["stage"] = "profiles"
        write_json(self.config, config)
        self.put(self.recheck("same"))
        self.cli("build")
        readme = (self.root / "README.md").read_text()
        self.assertIn("Домены источников", readme)
        self.assertIn("| 3 | 3 | 2026-12-04 |", readme)
        self.assertIn("На стадии рейтингов числовой балл появляется после достижения порогов расчёта.", readme)
        self.assertNotIn("60.0", readme)
        self.assertNotIn("60.0", self.cli("report", "--country", "TR").stdout)
        profiles = self.cli("report", "--min-score", "60", check=False)
        self.assertIn("available in pilot and ratings stages", profiles.stderr)
        config["stage"] = "ratings"
        write_json(self.config, config)
        passed = self.cli("report", "--country", "TR", "--tag", "area:hairline", "--min-score", "60")
        self.assertIn("60.0", passed.stdout)
        rejected = self.cli("report", "--country", "TR", "--min-score", "60.1")
        self.assertNotIn("Вымышленный хирург", rejected.stdout)
        self.assertIn("По выбранному порогу подходящих строк нет", rejected.stdout)
        self.assertNotEqual(self.cli("report", "--min-score", "NaN", check=False).returncode, 0)

    def test_entity_merge_and_case_correction_can_share_one_batch(self):
        first = self.get(SEARCH)
        first["entities"].append(
            {"id": "other-name", "kind": "surgeon", "name": "Сверенное имя", "aliases": []})
        self.put(first)
        correction = batch("2026-12-04-entity-correction", "reconcile")
        correction["entity_links"] = [{"from": f"{SEARCH}:surgeon", "into": f"{SEARCH}:other-name",
                                       "reason": "Synthetic confirmed identity."}]
        replacement = self.get(REVIEW)["cases"][0]
        replacement["supersedes"] = [f"{REVIEW}:one"]
        replacement["conclusions"][1]["entity"] = f"{SEARCH}:other-name"
        correction["cases"] = [replacement]
        self.put(correction)
        self.assertEqual(self.score(entity="other-name").score, 60)

    def test_video_card_records_only_the_media_reviewed(self):
        package = self.get(SEARCH)
        package["visits"][0]["url"] = "https://www.youtube.com/watch?v=Synthetic01"
        package["reports"][0]["basis"] = "patient_followup"
        package["reports"][0]["video"] = {
            "from_seconds": 10, "through_seconds": 45, "track": "manual", "verified_audio": False,
        }
        self.put(package)
        self.cli("build")
        card = (self.root / "EVIDENCE.md").read_text()
        self.assertIn("Synthetic01&t=10s", card)
        self.assertIn("прочитаны субтитры", card)
        self.assertNotIn("проверен звук", card)
        self.assertNotIn("просмотрены кадры", card)
        package["reports"][0]["video"].update(verified_audio=True, verified_visual=True)
        self.put(package)
        self.cli("build")
        self.assertIn("прочитаны субтитры, проверен звук, просмотрены кадры",
                      (self.root / "EVIDENCE.md").read_text())

    def test_local_captions_and_normalization(self):
        vtt = self.root / "fake.vtt"
        vtt.write_text("WEBVTT\n\nNOTE Synthetic\n\n00:00.000 --> 00:01.000\nFirst\n\n"
                       "02:10.123 --> 02:12.000 align:start\n<v Speaker>Synthetic &amp; timed\n")
        cues = json.loads(self.cli("captions", str(vtt), "--from", "130", "--through", "131").stdout)
        self.assertEqual(cues, [{"start_ms": 130123, "end_ms": 132000, "text": "Synthetic & timed"}])
        srt = self.root / "fake.srt"
        srt.write_text("1\n00:00:05,000 --> 00:00:06,100\nOne synthetic cue.\n")
        self.assertEqual(json.loads(self.cli("captions", str(srt)).stdout)[0]["end_ms"], 6100)
        self.assertEqual(self.cli("author-tag", logs="@Ｅxample\n").stdout.strip(), author_tag("example"))
        self.assertEqual(canonical_url("https://youtu.be/Synthetic01?t=12&si=demo"),
                         "https://www.youtube.com/watch?v=Synthetic01")
        with self.assertRaisesRegex(Invalid, "access credentials"):
            canonical_url("https://forum1.example/thread/17?token=synthetic")
