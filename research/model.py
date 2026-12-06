"""Load reviewed observations and enforce the relationships used in publication."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class Invalid(ValueError):
    """A malformed or inconsistent input record."""


SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*\Z")
TAG = re.compile(r"[a-f0-9]{64}\Z")
HOSTNAME = re.compile(r"[a-z0-9.-]+\.[a-z0-9-]+\Z")
BASIS = {
    "documented_patient_case", "patient_followup", "firsthand_patient",
    "provider", "secondary", "official_record",
}
PATIENT_EVIDENCE = {"documented_patient_case", "patient_followup", "firsthand_patient"}


def require(condition, message):
    if not condition:
        raise Invalid(message)


def keys(record, required, optional=""):
    require(isinstance(record, dict), "expected an object")
    missing = set(required.split()) - record.keys()
    unknown = record.keys() - set((required + " " + optional).split())
    require(not missing and not unknown, f"missing fields {sorted(missing)}, unknown fields {sorted(unknown)}")


def value(field, pattern=None):
    require(isinstance(field, str) and field.strip() == field and field, "expected nonempty trimmed text")
    if pattern is not None:
        require(pattern.fullmatch(field), f"invalid value: {field!r}")
    return field


def items(field):
    require(isinstance(field, list), "expected an array")
    return field


def choices(field, allowed):
    require(isinstance(field, str) and field in allowed, f"invalid choice: {field!r}")
    return field


def unique_choices(field, allowed):
    result = [choices(item, allowed) for item in items(field)]
    require(len(result) == len(set(result)), "duplicate values in an array")
    return result


def integer(field, minimum=0):
    require(type(field) is int and field >= minimum, f"expected an integer >= {minimum}")
    return field


def day(field):
    value(field, re.compile(r"\d{4}-\d{2}-\d{2}\Z"))
    return date.fromisoformat(field)


def instant(field):
    value(field, re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z"))
    return datetime.strptime(field, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def canonical_url(raw):
    value(raw)
    require(not re.search(r"[\s<>\\\x00-\x1f]", raw), "URL contains invalid characters")
    url = urlsplit(raw)
    require(url.scheme in {"http", "https"} and url.hostname and not url.username and not url.password,
            "expected an HTTP(S) URL without credentials")
    host = url.hostname
    require(HOSTNAME.fullmatch(host), "expected a public hostname")
    port = url.port
    authority = host if port in {None, 80 if url.scheme == "http" else 443} else f"{host}:{port}"
    query = parse_qsl(url.query, keep_blank_values=True)
    credential_params = {"access_token", "api_key", "auth_token", "password", "signature", "token"}
    require(not any(key.lower() in credential_params for key, _ in query), "URL may contain access credentials")
    query = [(key, val) for key, val in query if not key.lower().startswith("utm_")
             and key.lower() not in {"gclid", "fbclid"}]
    path = url.path or "/"
    if host == "youtu.be" or (host in {"www.youtube.com", "m.youtube.com", "youtube.com"}
                             and (path == "/watch" or path.startswith("/shorts/"))):
        video_ids = [val for key, val in query if key == "v"]
        if host == "youtu.be" or path.startswith("/shorts/"):
            video_ids = [path.rstrip("/").rsplit("/", 1)[-1]]
        require(len(video_ids) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_ids[0]),
                "expected one YouTube video ID")
        return f"https://www.youtube.com/watch?v={video_ids[0]}"
    return urlunsplit((url.scheme, authority, path, urlencode(query), ""))


def author_tag(handle):
    normalized = unicodedata.normalize("NFKC", value(handle)).casefold().removeprefix("@")
    value(normalized)
    return hashlib.sha256(normalized.encode()).hexdigest()


def _json_object(pairs):
    record = {}
    for key, item in pairs:
        require(key not in record, f"duplicate JSON key: {key}")
        record[key] = item
    return record


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal, object_pairs_hook=_json_object)


def _weight(field, minimum=0, maximum=None):
    require(type(field) in {int, Decimal}, "expected a finite numeric weight")
    weight = Decimal(field)
    require(weight.is_finite() and weight >= minimum and (maximum is None or weight <= maximum),
            "weight outside the allowed range")
    return weight


def read_config(path):
    config = read_json(path)
    keys(config, "schema version stage countries categories aspects weights source_multipliers "
                 "minimum_independent_groups minimum_total_weight prior_weight",
         "current_window_years report_as_of strict_minimum_independent_groups strict_minimum_total_weight")
    require(type(config["schema"]) is int and config["schema"] == 1, "unsupported schema")
    value(config["version"])
    choices(config["stage"], {"draft", "pilot", "profiles", "ratings"})
    integer(config.setdefault("current_window_years", 5), 1)
    if config.get("report_as_of") is not None:
        day(config["report_as_of"])
    for name, pattern in (("countries", r"[A-Z]{2}"), ("categories", r"[a-z-]+:[a-z-]+")):
        require(isinstance(config[name], dict) and config[name], f"expected a nonempty {name} mapping")
        for code, label in config[name].items():
            value(code, re.compile(pattern))
            value(label)
    keys(config["aspects"], "result recovery care")
    for aspect in config["aspects"].values():
        keys(aspect, "label min_followup_months")
        value(aspect["label"])
        integer(aspect["min_followup_months"])
    keys(config["weights"], "baseline strict")
    for profile in config["weights"].values():
        keys(profile, " ".join(BASIS))
        for basis, weight in profile.items():
            profile[basis] = _weight(weight, maximum=1)
            if basis in {"provider", "secondary", "official_record"}:
                require(weight == 0, f"{basis} cannot contribute to outcome scores")
    multipliers = config["source_multipliers"]
    require(isinstance(multipliers, dict), "expected a mapping of source hostnames to multipliers")
    for host, multiplier in multipliers.items():
        value(host, HOSTNAME)
        multipliers[host] = _weight(multiplier, maximum=1)
    integer(config["minimum_independent_groups"], 1)
    require(_weight(config["minimum_total_weight"]) > 0, "minimum total weight must be positive")
    integer(config.setdefault("strict_minimum_independent_groups", config["minimum_independent_groups"]), 1)
    require(_weight(config.setdefault("strict_minimum_total_weight", config["minimum_total_weight"])) > 0,
            "strict minimum total weight must be positive")
    require(_weight(config["prior_weight"]) > 0, "prior weight must be positive")
    return config


@dataclass(frozen=True)
class EntityLink:
    target: str
    run_id: str


@dataclass
class Dataset:
    config: dict
    runs: dict = field(default_factory=dict)
    entity_plans: dict = field(default_factory=dict)
    entities: dict = field(default_factory=dict)
    visits: dict = field(default_factory=dict)
    followups: dict = field(default_factory=dict)
    reports: dict = field(default_factory=dict)
    cases: dict = field(default_factory=dict)
    alerts: dict = field(default_factory=dict)
    entity_links: dict[str, EntityLink] = field(default_factory=dict)
    case_replacements: dict = field(default_factory=dict)
    retired_alerts: dict[str, str] = field(default_factory=dict)

    def entity_id(self, ref):
        while ref in self.entity_links:
            ref = self.entity_links[ref].target
        return ref

    def select_entity(self, ref, country):
        require(ref in self.entities, f"unknown entity: {ref}")
        entity_id = self.entity_id(ref)
        entity = self.entities[entity_id]
        require(entity.get("country", country) == country, f"clinic {ref} is outside {country}")
        return entity_id

    def active_cases(self):
        return {
            ref: case for ref, case in self.cases.items() if ref not in self.case_replacements
        }

    def active_alerts(self):
        return {
            ref: alert for ref, alert in self.alerts.items() if ref not in self.retired_alerts
        }


def _register(table, run, record):
    ref = f"{run['id']}:{value(record['id'], SLUG)}"
    require(ref not in table, f"duplicate record {ref}")
    table[ref] = record
    return ref


def _validate_run(run, config, *, candidate=False):
    keys(run, "schema id mode provenance scope",
         "queries visits entities reports cases case_splits alerts alert_withdrawals "
         "entity_links entity_unlinks progress followups")
    require(type(run["schema"]) is int and run["schema"] == config["schema"], "unsupported run schema")
    value(run["id"], SLUG)
    mode = choices(run["mode"], {"search", "recheck", "reconcile"})
    provenance = run["provenance"]
    keys(provenance, "operator agent model session protocol base_commit started_at finished_at", "workspace")
    for name in ("operator", "agent", "model", "session", "protocol"):
        value(provenance[name])
    value(provenance["base_commit"], re.compile(r"[a-f0-9]{40}\Z"))
    if "workspace" in provenance:
        choices(provenance["workspace"], {"clean", "modified"})
    require(instant(provenance["started_at"]) <= instant(provenance["finished_at"]), "run dates reversed")
    scope = run["scope"]
    keys(scope, "country languages from through focus", "entity plan plan_digest")
    choices(scope["country"], config["countries"])
    languages = [value(lang, LANGUAGE) for lang in items(scope["languages"])]
    require(languages and len(set(languages)) == len(languages), "expected unique scope languages")
    require(day(scope["from"]) <= day(scope["through"]) <= instant(provenance["finished_at"]).date(),
            "invalid scope dates")
    value(scope["focus"])
    if "entity" in scope:
        value(scope["entity"])
        require(mode in {"search", "recheck"}, "entity scope requires search or recheck")
    has_plan = mode == "search" and "entity" in scope
    require(has_plan == ("plan" in scope) == ("plan_digest" in scope),
            "entity search requires both plan and plan_digest")
    if has_plan:
        value(scope["plan"], SLUG)
        value(scope["plan_digest"], TAG)
    allowed = {
        "search": {"queries", "visits", "entities", "reports", "progress", "followups"},
        "recheck": {"visits", "entities", "reports"},
        "reconcile": {"cases", "case_splits", "alerts", "alert_withdrawals",
                      "entity_links", "entity_unlinks", "followups"},
    }
    require(not (run.keys() - {"schema", "id", "mode", "provenance", "scope", *allowed[mode]}),
            f"unexpected collections for {mode} mode")
    if "progress" in run:
        progress = run["progress"]
        keys(progress, "status reason next", "examined")
        choices(progress["status"], {"partial", "complete"})
        value(progress["reason"])
        require(progress["status"] != "complete" or progress["next"] is None,
                "complete screening cannot have a next step")
        if progress["next"] is not None:
            value(progress["next"])
        if "examined" in progress:
            examined = progress["examined"]
            require(isinstance(examined, dict), "expected an object of examined result counts")
            for tag, count in examined.items():
                choices(tag, config["categories"])
                integer(count)
    required = {"search": ("queries",), "recheck": ("visits",), "reconcile": allowed["reconcile"] - {"case_splits"}}
    require(any(run.get(field) for field in required[mode]), f"empty {mode} run")
    if mode == "search":
        _validate_queries(run, config, candidate)


def _run_time(run, field):
    require(run["provenance"]["started_at"] <= field <= run["provenance"]["finished_at"],
            "record time outside its run")


def _validate_queries(run, config, candidate):
    queries = items(run["queries"])
    for query in queries:
        keys(query, "resource text language sort at depth status", "scenario positions exhausted")
        for name in ("resource", "text", "sort"):
            value(query[name])
        choices(query["language"], run["scope"]["languages"])
        instant(query["at"])
        _run_time(run, query["at"])
        integer(query["depth"])
        choices(query["status"], {"read", "empty", "blocked"})
        require((query["depth"] > 0) == (query["status"] == "read"), "query depth disagrees with its status")
        if "exhausted" in query:
            require("plan" in run["scope"] and type(query["exhausted"]) is bool and query["status"] == "read",
                    "exhausted requires a read query in an entity plan")
    structured = any("positions" in query or "scenario" in query for query in queries)
    if candidate or structured or "entity" in run["scope"]:
        require(all("positions" in query and "scenario" in query for query in queries),
                "search candidate requires result positions and a scenario for each query")
        require("examined" in run.get("progress", {}), "screening requires progress.examined")
        require(run["provenance"].get("workspace") == "clean", "screening requires a clean workspace")
    if not structured:
        return
    for query in queries:
        scenario = choices(query["scenario"], config["categories"])
        require(scenario in run["progress"]["examined"], "query scenario missing from examined counts")
        positions = items(query["positions"])
        require(len(positions) == query["depth"], "query depth disagrees with its positions")
        ranks = set()
        for position in positions:
            keys(position, "rank url outcome visit reason")
            rank = integer(position["rank"], 1)
            require(rank not in ranks, "duplicate result rank")
            ranks.add(rank)
            require(canonical_url(position["url"]) == position["url"], "position URL is not canonical")
            choices(position["outcome"], {"read", "partial", "blocked", "gone", "skipped"})
            value(position["reason"])
            if position["outcome"] != "skipped" or position["visit"] is not None:
                value(position["visit"])


def plan_query_key(query):
    return tuple(query[field] for field in ("resource", "text", "language", "sort", "scenario"))


def plan_digest(plan):
    normalized = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _read_entity_plan(path, config):
    require(path.is_file() and not path.is_symlink(), "expected a regular plan file")
    plan = read_json(path)
    keys(plan, "id entity country from through queries")
    require(value(plan["id"], SLUG) == path.stem, "filename must match the plan ID")
    value(plan["entity"])
    choices(plan["country"], config["countries"])
    require(day(plan["from"]) <= day(plan["through"]), "invalid plan dates")
    queries = items(plan["queries"])
    require(queries, "empty entity plan")
    seen = set()
    for query in queries:
        keys(query, "resource text language sort scenario depth")
        for name in ("resource", "text", "sort"):
            value(query[name])
        value(query["language"], LANGUAGE)
        choices(query["scenario"], config["categories"])
        integer(query["depth"], 1)
        key = plan_query_key(query)
        require(key not in seen, "duplicate planned query")
        seen.add(key)
    return plan


def _load_entity_scope(data, run):
    scope = run["scope"]
    if "entity" not in scope:
        return
    entity = data.select_entity(scope["entity"], scope["country"])
    if "plan" not in scope:
        return
    plan = data.entity_plans[choices(scope["plan"], data.entity_plans)]
    require(scope["plan_digest"] == plan_digest(plan), "entity plan digest disagrees with the saved version")
    require(all(scope[field] == plan[field] for field in ("country", "from", "through"))
            and entity == data.select_entity(plan["entity"], plan["country"]),
            "search scope disagrees with its entity plan")
    planned = {plan_query_key(query): query["depth"] for query in plan["queries"]}
    for query in run["queries"]:
        key = plan_query_key(query)
        require(key in planned, "search query is outside its entity plan")
        require(all(position["rank"] <= planned[key] for position in query["positions"]),
                "search rank exceeds planned depth")


def _load_screening(data, run, totals):
    queries = run.get("queries", [])
    if not queries or "positions" not in queries[0]:
        return
    scope = run["scope"]
    assignment = ((scope["plan"],) if "plan" in scope else
                  (scope["country"], tuple(sorted(scope["languages"])), scope["from"], scope["through"], scope["focus"]))
    examined = totals.setdefault(assignment, Counter())
    for query in queries:
        examined[query["scenario"]] += len(query["positions"])
        for position in query["positions"]:
            if position["visit"] is None:
                continue
            ref = choices(position["visit"], data.visits)
            visit = data.visits[ref]
            country = data.runs[ref.split(":")[0]]["scope"]["country"]
            require(ref.split(":")[0] == run["id"] or position["outcome"] == "skipped",
                    "only skipped positions can link to a past visit")
            require(position["url"] == visit["url"] and country == scope["country"]
                    and position["outcome"] in {visit["status"], "skipped"}, "position and visit disagree")
    require(examined == Counter(run["progress"]["examined"]), "screening counts disagree with logged positions")


def _load_followups(data, run):
    for followup in items(run.get("followups", [])):
        keys(followup, "visit reason")
        ref = choices(followup["visit"], data.visits)
        owner = data.runs[ref.split(":")[0]]
        require(owner["scope"]["country"] == run["scope"]["country"], "followup country disagrees with visit")
        require(data.visits[ref]["status"] in {"partial", "blocked", "gone"},
                "followup requires a visit with incomplete access")
        require(ref not in data.followups, "duplicate followup visit")
        data.followups[ref] = value(followup["reason"])


def pending_followups(data):
    def segment(ref, visit):
        return data.runs[ref.split(":")[0]]["scope"]["country"], *visit_key(visit)

    latest = {}
    read_at = {}
    for ref, visit in data.visits.items():
        key = segment(ref, visit)
        if key not in latest or (visit["at"], ref) > (data.visits[latest[key]]["at"], latest[key]):
            latest[key] = ref
        if visit["status"] == "read":
            read_at[key] = max(visit["at"], read_at.get(key, ""))
    pending = {}
    for ref, reason in sorted(data.followups.items(), key=lambda item: (data.visits[item[0]]["at"], item[0])):
        visit = data.visits[ref]
        key = segment(ref, visit)
        if read_at.get(key, "") <= visit["at"]:
            pending[latest[key]] = reason
    return pending


def _load_entity(data, run, entity):
    keys(entity, "id kind name aliases", "country city")
    choices(entity["kind"], {"surgeon", "clinic"})
    value(entity["name"])
    aliases = [value(alias) for alias in items(entity["aliases"])]
    require(len(aliases) == len(set(aliases)), "duplicate entity aliases")
    if entity["kind"] == "clinic":
        require(entity.get("country") == run["scope"]["country"], "clinic and run country disagree")
        value(entity.get("city"))
    else:
        require("country" not in entity and "city" not in entity, "location belongs to the operation and clinic")
    _register(data.entities, run, entity)


def _load_visit(data, run, visit):
    keys(visit, "id url at status coverage note", "previous verdict recorded_at")
    require(canonical_url(visit["url"]) == visit["url"], "visit URL is not canonical")
    instant(visit["at"])
    _run_time(run, visit["at"])
    if "recorded_at" in visit:
        instant(visit["recorded_at"])
        require(visit["at"] <= visit["recorded_at"], "visit recorded before it was observed")
        _run_time(run, visit["recorded_at"])
    elif run.get("queries") and "positions" in run["queries"][0]:
        raise Invalid("screening visit requires recorded_at")
    choices(visit["status"], {"read", "partial", "blocked", "gone"})
    value(visit["coverage"])
    value(visit["note"])
    if run["mode"] == "recheck":
        predecessor = data.visits[choices(visit.get("previous"), data.visits)]
        require(visit["previous"].split(":")[0] != run["id"], "recheck must link to a prior run")
        require(visit["at"] > predecessor["at"], "recheck must follow the original visit")
        require(visit_key(visit) == visit_key(predecessor), "recheck must preserve the previous URL and coverage")
        scope = run["scope"]
        require(data.runs[visit["previous"].split(":")[0]]["scope"]["country"] == scope["country"],
                "recheck country disagrees with the previous run")
        require(scope["from"] <= predecessor["at"][:10] <= scope["through"],
                "previous visit outside recheck window")
        choices(visit.get("verdict"), {"same", "changed", "unavailable", "access_restored"})
        require((visit["verdict"] == "unavailable") == (visit["status"] != "read"),
                "recheck verdict disagrees with access status")
        require(visit["verdict"] != "access_restored" or predecessor["status"] != "read",
                "restored access requires an earlier incomplete visit")
    else:
        require("previous" not in visit and "verdict" not in visit, "only rechecks link to previous visits")
    _register(data.visits, run, visit)


def visit_key(visit):
    return visit["url"], visit["coverage"]


def _load_report(data, run, report):
    keys(report, "id visit locator language published_on basis summary author targets followup_months",
         "conflict video price")
    ref = choices(report["visit"], data.visits)
    visit = data.visits[ref]
    require(ref.split(":")[0] == run["id"] and visit["status"] in {"read", "partial"},
            "report requires an accessible visit in its own run")
    value(report["locator"])
    choices(report["language"], run["scope"]["languages"])
    if report["published_on"] is not None:
        published = day(report["published_on"])
        scope = run["scope"]
        require(published.isoformat() <= visit["at"][:10], "report is newer than its visit")
        if run["mode"] == "search":
            require(scope["from"] <= published.isoformat() <= scope["through"], "report outside search window")
    choices(report["basis"], BASIS)
    value(report["summary"])
    if report["followup_months"] is not None:
        integer(report["followup_months"])
    if report["basis"] in {"documented_patient_case", "patient_followup"}:
        require(report["followup_months"] is not None, "follow-up evidence requires a documented interval")
    if report["author"] is not None:
        keys(report["author"], "platform tag")
        value(report["author"]["platform"], SLUG)
        value(report["author"]["tag"], TAG)
    if "conflict" in report:
        value(report["conflict"])
    if "price" in report:
        price = report["price"]
        keys(price, "amount currency kind included", "as_of grafts")
        require(_weight(price["amount"]) > 0, "price must be positive")
        value(price["currency"], re.compile(r"[A-Z]{3}"))
        choices(price["kind"], {"advertised", "quoted", "paid"})
        value(price["included"])
        if price.get("as_of") is not None:
            require(day(price["as_of"]).isoformat() <= visit["at"][:10], "price date is newer than its visit")
        if price.get("grafts") is not None:
            integer(price["grafts"], minimum=1)
    seen = set()
    for target in items(report["targets"]):
        keys(target, "entity role")
        entity = data.entities[choices(target["entity"], data.entities)]
        choices(target["role"], {"operator", "clinical_stage", "facility", "aftercare", "mentioned"})
        if entity["kind"] == "clinic":
            require(entity["country"] == run["scope"]["country"], "report and clinic country disagree")
            choices(target["role"], {"facility", "aftercare", "mentioned"})
        else:
            choices(target["role"], {"operator", "clinical_stage", "aftercare", "mentioned"})
        require(target["entity"] not in seen, "duplicate report target")
        seen.add(target["entity"])
    location = urlsplit(visit["url"])
    is_video = location.hostname == "www.youtube.com" and location.path == "/watch"
    require(is_video == ("video" in report), "YouTube reports require video metadata")
    if is_video:
        video = report["video"]
        keys(video, "from_seconds through_seconds track verified_audio", "verified_visual")
        require(integer(video["from_seconds"]) < integer(video["through_seconds"]), "invalid video interval")
        choices(video["track"], {"manual", "automatic", "audio", "translated"})
        require(type(video["verified_audio"]) is bool, "verified_audio must be boolean")
        require(type(video.get("verified_visual", False)) is bool, "verified_visual must be boolean")
        if video["track"] in {"automatic", "translated"}:
            require(video["verified_audio"] or report["basis"] == "secondary",
                    "automatic or translated scoring evidence requires audio verification")
    _register(data.reports, run, report)


def _load_entity_link(data, run, link):
    keys(link, "from into reason")
    old = choices(link["from"], data.entities)
    new = choices(link["into"], data.entities)
    value(link["reason"])
    require(old != new and old not in data.entity_links and new not in data.entity_links, "invalid entity merge")
    require(data.entities[old]["kind"] == data.entities[new]["kind"], "entity kinds disagree")
    require(data.entities[old].get("country") == data.entities[new].get("country"), "clinic countries disagree")
    data.entity_links[old] = EntityLink(new, run["id"])


def _load_entity_unlink(data, run, unlink):
    keys(unlink, "from previous reason")
    source = choices(unlink["from"], data.entities)
    previous = choices(unlink["previous"], data.runs)
    value(unlink["reason"])
    active = data.entity_links.get(source)
    require(active is not None and active.run_id == previous and previous != run["id"],
            f"entity link for {source} no longer matches {previous}")
    del data.entity_links[source]


def source_key(data, report):
    return data.visits[report["visit"]]["url"], report["locator"]


def _report_country(data, report_ref):
    return data.runs[report_ref.split(":")[0]]["scope"]["country"]


def _load_case(data, run, case):
    keys(case, "id supersedes status reports tags conclusions reason dependencies procedure_year")
    choices(case["status"], {"accepted", "hold", "excluded"})
    value(case["reason"])
    unique_choices(case["tags"], data.config["categories"])
    if case["procedure_year"] is not None:
        require(integer(case["procedure_year"], 1900) <= instant(run["provenance"]["finished_at"]).year,
                "procedure year is newer than the review")
    dependencies = [value(key, SLUG) for key in items(case["dependencies"])]
    require(len(set(dependencies)) == len(dependencies), "duplicate dependency keys")
    refs = unique_choices(case["reports"], data.reports)
    require(refs, "case must link to at least one report")
    require(all(_report_country(data, ref) == run["scope"]["country"] for ref in refs), "case countries disagree")
    supersedes = unique_choices(case["supersedes"], data.cases)
    for ref in supersedes:
        require(ref not in data.case_replacements, "case already superseded; reconcile against the newest decision")
        require(ref.split(":")[0] != run["id"], "case may only supersede a prior run")
        require(set(data.cases[ref]["reports"]) <= set(refs), "supersession must retain historical report references")
    conclusions = items(case["conclusions"])
    require(bool(conclusions) == (case["status"] == "accepted"), "only accepted cases have conclusions")
    seen = set()
    for conclusion in conclusions:
        keys(conclusion, "entity aspect direction supports reason")
        entity = choices(conclusion["entity"], data.entities)
        aspect = choices(conclusion["aspect"], data.config["aspects"])
        key = (data.entity_id(entity), aspect)
        require(key not in seen, "duplicate conclusion for an entity and aspect")
        seen.add(key)
        choices(conclusion["direction"], {"positive", "mixed", "negative"})
        value(conclusion["reason"])
        supports = unique_choices(conclusion["supports"], refs)
        require(supports, "conclusion must have support")
        for support in supports:
            report = data.reports[support]
            _check_support(data, report, entity, aspect)
    replacement = _register(data.cases, run, case)
    for ref in supersedes:
        data.case_replacements[ref] = (replacement,)


def _load_case_splits(data, run):
    destinations = set()
    for split in items(run.get("case_splits", [])):
        keys(split, "previous replacements reason")
        previous = choices(split["previous"], data.cases)
        require(previous not in data.case_replacements, "case already superseded; reconcile against the newest decision")
        require(previous.split(":")[0] != run["id"], "split must replace a prior decision")
        value(split["reason"])
        replacements = unique_choices(split["replacements"], data.cases)
        require(len(replacements) >= 2, "split needs at least two replacement cases")
        remaining = set(data.cases[previous]["reports"])
        for ref in replacements:
            require(ref.split(":")[0] == run["id"] and not data.cases[ref]["supersedes"],
                    "split replacements must be new cases without supersedes in the same run")
            require(ref not in destinations, "split result is assigned to multiple previous cases")
            observations = set(data.cases[ref]["reports"])
            require(remaining.intersection(observations), "split result must retain a previously assigned report")
            remaining.difference_update(observations)
            destinations.add(ref)
        require(not remaining, "split must reassign every report from the previous case")
        data.case_replacements[previous] = tuple(replacements)


def _check_support(data, report, entity, aspect):
    require(report["basis"] in PATIENT_EVIDENCE and not report.get("conflict"),
            "support is ineligible for outcome scoring")
    if data.entities[entity]["kind"] == "clinic":
        roles = {"facility"} if aspect == "result" else {"facility", "aftercare"}
    else:
        roles = {"operator"} if aspect == "result" else {"operator", "clinical_stage", "aftercare"}
    require(any(data.entity_id(target["entity"]) == data.entity_id(entity) and target["role"] in roles
                for target in report["targets"]), "support does not establish the required role")


def _check_alert_source(data, alert, country):
    ref = alert["source"]
    report = data.reports[ref]
    entity = data.entity_id(alert["entity"])
    require(report["basis"] == "official_record" and report["published_on"] is not None
            and not report.get("conflict") and _report_country(data, ref) == country
            and any(data.entity_id(target["entity"]) == entity for target in report["targets"]),
            "alert requires a dated official record for its country and entity")


def _load_alert(data, run, alert):
    keys(alert, "id entity kind status source supersedes reason")
    entity = data.entity_id(choices(alert["entity"], data.entities))
    choices(alert["kind"], {"restriction", "official_finding"})
    choices(alert["status"], {"current", "resolved", "uncertain"})
    value(alert["reason"])
    ref = choices(alert["source"], data.reports)
    _check_alert_source(data, alert, run["scope"]["country"])
    prior = alert["supersedes"]
    if prior is not None:
        previous = data.alerts[choices(prior, data.alerts)]
        require(prior not in data.retired_alerts,
                "alert already superseded or withdrawn; reconcile against the newest decision")
        require(prior.split(":")[0] != run["id"] and data.entity_id(previous["entity"]) == entity
                and previous["kind"] == alert["kind"] and _report_country(data, previous["source"]) == _report_country(data, ref)
                and data.reports[ref]["published_on"] >= data.reports[previous["source"]]["published_on"],
                "alert supersession disagrees with the previous decision")
        data.retired_alerts[prior] = run["id"]
    _register(data.alerts, run, alert)


def _load_alert_withdrawal(data, run, withdrawal):
    keys(withdrawal, "previous reason")
    prior = choices(withdrawal["previous"], data.alerts)
    value(withdrawal["reason"])
    require(prior not in data.retired_alerts,
            "alert already superseded or withdrawn; reconcile against the newest decision")
    require(prior.split(":")[0] != run["id"]
            and _report_country(data, data.alerts[prior]["source"]) == run["scope"]["country"],
            "alert withdrawal must reference a prior decision in the same country")
    data.retired_alerts[prior] = run["id"]


def _validate_active_attribution(data):
    for ref, case in data.active_cases().items():
        for conclusion in case["conclusions"]:
            for support in conclusion["supports"]:
                try:
                    _check_support(data, data.reports[support], conclusion["entity"], conclusion["aspect"])
                except Invalid as error:
                    raise Invalid(f"case {ref} needs attribution review: {error}") from error
    for ref, alert in data.active_alerts().items():
        try:
            run_id = ref.split(":")[0]
            _check_alert_source(data, alert, data.runs[run_id]["scope"]["country"])
        except Invalid as error:
            raise Invalid(f"alert {ref} needs attribution review: {error}") from error


def _validate_active_cases(data):
    owner = {}
    for ref, case in data.active_cases().items():
        for report_ref in case["reports"]:
            key = source_key(data, data.reports[report_ref])
            require(owner.setdefault(key, ref) == ref, f"overlapping case decisions: {owner[key]}, {ref}")
        conclusions = [(data.entity_id(item["entity"]), item["aspect"]) for item in case["conclusions"]]
        require(len(set(conclusions)) == len(conclusions), f"reconcile overlapping entity conclusions in {ref}")


def _validate_active_alerts(data):
    owner = {}
    for ref, alert in data.active_alerts().items():
        key = (data.entity_id(alert["entity"]), alert["kind"], source_key(data, data.reports[alert["source"]]))
        require(owner.setdefault(key, ref) == ref, f"overlapping alert decisions: {owner[key]}, {ref}")


def require_pilot_path(path):
    resolved = path.resolve()
    require(not any((directory / ".git").exists() for directory in (resolved, *resolved.parents)),
            "pilot data must stay outside Git checkouts")


def load_dataset(config_path, runs_path, *, candidate=None):
    data = Dataset(read_config(config_path))
    require(runs_path.is_dir(), f"missing runs directory: {runs_path}")
    paths = sorted(runs_path.glob("*.json"))
    plans_path = runs_path.parent / "entity-plans"
    stage = data.config["stage"]
    if candidate is not None:
        require(candidate.suffix == ".json", "candidate must have a .json filename")
        require(not any(path.name == candidate.name for path in paths), "candidate run already exists")
        paths.append(candidate)
    if stage == "pilot":
        require_pilot_path(config_path.parent)
        require_pilot_path(runs_path)
        require_pilot_path(plans_path)
        if candidate is not None:
            require_pilot_path(candidate)
    require(not paths or stage != "draft", "approve the pilot before adding research runs")
    if plans_path.exists():
        require(plans_path.is_dir(), "expected a directory for entity plans")
    for path in sorted(plans_path.glob("*.json")):
        try:
            plan = _read_entity_plan(path, data.config)
        except ValueError as error:
            raise Invalid(f"{path.name}: {error}") from error
        data.entity_plans[plan["id"]] = plan
    batches = []
    for path in paths:
        try:
            require(path.is_file() and not path.is_symlink(), "expected a regular file")
            run = read_json(path)
            _validate_run(run, data.config, candidate=path == candidate)
            require(path.stem == run["id"], "filename must match the run ID")
        except ValueError as error:
            raise Invalid(f"{path.name}: {error}") from error
        batches.append((run["provenance"]["started_at"], run["id"], run))
    sessions = set()
    screening_totals = {}
    for _, run_id, run in sorted(batches):
        try:
            session = run["provenance"]["session"]
            require(session not in sessions, "duplicate session")
            sessions.add(session)
            data.runs[run_id] = run
            _load_entity_scope(data, run)
            for unlink in items(run.get("entity_unlinks", [])):
                _load_entity_unlink(data, run, unlink)
            for link in items(run.get("entity_links", [])):
                _load_entity_link(data, run, link)
            for withdrawal in items(run.get("alert_withdrawals", [])):
                _load_alert_withdrawal(data, run, withdrawal)
            for name, loader in (
                ("entities", _load_entity), ("visits", _load_visit), ("reports", _load_report),
                ("cases", _load_case), ("alerts", _load_alert),
            ):
                for record in items(run.get(name, [])):
                    loader(data, run, record)
            _load_screening(data, run, screening_totals)
            _load_followups(data, run)
            _load_case_splits(data, run)
        except ValueError as error:
            raise Invalid(f"{run_id}: {error}") from error
    _validate_active_cases(data)
    _validate_active_alerts(data)
    _validate_active_attribution(data)
    for plan in data.entity_plans.values():
        data.select_entity(plan["entity"], plan["country"])
    return data
