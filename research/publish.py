"""Render the public tables and their audit trail from the same snapshot."""

from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
import html
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from .aggregate import ranking_score
from .entity_search import entity_history
from .model import pending_followups, require, source_key, visit_key
from .score import case_categories, case_period, outcomes, reporting_period, stale_reports, summarize


START = "<!-- research:begin -->"
END = "<!-- research:end -->"
KIND = {"clinic": "Клиники", "surgeon": "Хирурги"}
ACCESS = {"read": "Прочитано", "partial": "Частично", "blocked": "Недоступно", "gone": "Удалено"}
VERDICTS = {
    "same": "Без изменений", "changed": "Изменилось", "unavailable": "Недоступно",
    "access_restored": "Доступ восстановлен",
}
DIRECTIONS = {"positive": "Положительное", "mixed": "Смешанное", "negative": "Отрицательное"}
CATEGORY_FACETS = {
    "method": "Забор",
    "implantation": "Имплантация",
    "area": "Зона",
    "goal": "Цель",
    "donor": "Донорская зона",
    "complexity": "Сложность",
}
ALERT_KIND = {"restriction": "Официальное ограничение", "official_finding": "Вывод надзорного органа"}
ALERT_STATUS = {"current": "Действует", "resolved": "Закрыто", "uncertain": "Статус уточняется"}
PRICE_KIND = {"advertised": "Объявлено", "quoted": "Предложено", "paid": "Уплачено, со слов автора"}
STAGE_LABEL = {
    "draft": "до пилота",
    "pilot": "локальный пилот",
    "profiles": "публикация профилей",
    "ratings": "публикация рейтингов",
}
SCORED_STAGES = {"pilot", "ratings"}
PERIOD_LABEL = {"current": "текущий срез", "historical": "история", "undated": "вне текущего среза"}


def md(text):
    escaped = html.escape(str(text), quote=False)
    return re.sub(r"([\\`*_\[\]|~$])", r"\\\1", " ".join(escaped.split()))


def link(label, target):
    return f"[{md(label)}](<{target.replace('|', '%7C')}>)"


def table(headers, rows):
    return [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def score_text(signal):
    return "—" if signal.score is None else f"{signal.score:.1f}"


def sensitivity_cell(signal, baseline=None):
    change = ""
    if baseline is not None and baseline.score != signal.score:
        if signal.score is None:
            change = " ↓ снят"
        elif baseline.score is None:
            change = " ↑ появился"
        else:
            delta = round(signal.score - baseline.score, 1)
            if delta:
                change = f" ({delta:+.1f})"
    return f"{score_text(signal)}{change} · {signal.count} / {signal.weight:.2f}"


def sensitivity_report(data, country_filter=None, tags=()):
    config = data.config
    require(config["stage"] in SCORED_STAGES, "score sensitivity is available in pilot and ratings stages")

    as_of, first_year = reporting_period(data)
    lines = [
        "# Чувствительность баллов", "",
        "Меняются веса классов или учёт совпавшего ника между площадками. "
        "В каждой ячейке указаны балл, число групп и сумма весов.",
        "Изменения показаны относительно базового сценария.",
        f"Порог балла · от {config['minimum_independent_groups']} групп и веса {config['minimum_total_weight']}.",
        f"Для строгих весов · от {config['strict_minimum_independent_groups']} групп и веса {config['strict_minimum_total_weight']}.",
    ]
    if as_of:
        lines.extend(("", f"Срез на **{as_of} · UTC**, операции с **{first_year}** года."))
    if tags:
        labels = category_labels(config)
        lines.extend(("", "Пересечение категорий · " + ", ".join(md(labels[tag]) for tag in tags)))

    cohorts = [
        (country, entity, aspect, contributions)
        for (country, category, entity, aspect), contributions in outcomes(data, tags).items()
        if category == "all" and (country_filter is None or country == country_filter)
    ]
    cohorts.sort(key=lambda row: (
        row[0], data.entities[row[1]]["kind"], data.entities[row[1]]["name"].casefold(), row[1], row[2],
    ))
    rows = []
    for country, entity, aspect, contributions in cohorts:
        baseline = summarize(data, contributions, "baseline")
        weights = summarize(data, contributions, "strict", match_cross_platform=False)
        linkage = summarize(data, contributions, "baseline", match_cross_platform=True)
        strict = summarize(data, contributions, "strict")
        if aspect == "result" and not any((data.reports[ref]["followup_months"] or 0) >= 12
                                          for c in contributions for ref in c.reports):
            weights = replace(weights, score=None)
            strict = replace(strict, score=None)
        rows.append((
            md(config["countries"][country]), subject_name(data.entities[entity]),
            md(config["aspects"][aspect]["label"]), sensitivity_cell(baseline),
            sensitivity_cell(weights, baseline), sensitivity_cell(linkage, baseline), sensitivity_cell(strict, baseline),
        ))
    if rows:
        lines.extend(("", *table(
            ("Страна", "Клиника или хирург", "Показатель", "Базовый", "Только веса",
             "Только связи авторов", "Оба изменения"), rows,
        )))
    else:
        lines.extend(("", "В выбранном срезе пока нет результатов для сравнения."))
    return "\n".join(lines)


def anchor(ref):
    return f"case-{ref.replace(':', '--')}"


def subject_name(entity):
    if entity["kind"] == "clinic":
        return md(f"{entity['name']} ({entity['city']})")
    return md(entity["name"])


def country_flag(country):
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in country)


def case_links(refs):
    return ", ".join(link(index, f"EVIDENCE.md#{anchor(ref)}") for index, ref in enumerate(refs, 1))


def category_labels(config):
    labels = {"all": "Все случаи", **config["categories"]}
    for facet in sorted({tag.split(":")[0] for tag in config["categories"]}):
        labels[f"{facet}:unknown"] = f"{CATEGORY_FACETS.get(facet, facet)} · неизвестно"
    return labels


def source_coverage(data, contributions, latest_confirmed):
    sources = [data.visits[data.reports[ref]["visit"]] for entry in contributions for ref in entry.reports]
    domains = {urlsplit(source["url"]).hostname for source in sources}
    last_checked = max(max(source["at"], latest_confirmed.get(visit_key(source), "")) for source in sources)
    return str(len(domains)), last_checked[:10]


def archive_rows(data, accepted, first_year, country_filter, tags, current_results):
    archived = defaultdict(list)
    selected_tags = set(tags)
    for ref, case in accepted.items():
        country = data.runs[ref.split(":")[0]]["scope"]["country"]
        if country_filter and country_filter != country:
            continue
        if case_period(case, first_year) == "current" or not selected_tags.issubset(
            case_categories(data.config, case["tags"]),
        ):
            continue
        entities = {data.entity_id(item["entity"]) for item in case["conclusions"]}
        for entity in entities:
            archived[country, entity].append(ref)

    for country, entity in sorted(archived, key=lambda key: (
        data.config["countries"][key[0]], data.entities[key[1]]["name"].casefold(), key[1],
    )):
        refs = sorted(archived[country, entity])
        years = {accepted[ref]["procedure_year"] for ref in refs}
        dates = [str(year) for year in sorted(years - {None})]
        if None in years:
            dates.append("неизвестен")
        status = "См. текущий срез" if (country, entity) in current_results else "— · нет данных в срезе"
        yield (md(data.config["countries"][country]), subject_name(data.entities[entity]),
               ", ".join(dates), status, case_links(refs))


def clinic_catalog(data, country_filter):
    clinics = [
        (ref, entity) for ref, entity in data.entities.items()
        if entity["kind"] == "clinic" and ref == data.entity_id(ref)
        and (country_filter is None or entity["country"] == country_filter)
    ]
    if not clinics:
        return []

    held_by_report = defaultdict(set)
    for ref, case in data.active_cases().items():
        if case["status"] == "hold":
            for report in case["reports"]:
                held_by_report[report].add(ref)

    rows = []
    for ref, clinic in sorted(clinics, key=lambda item: (
        item[1]["country"], item[1]["name"].casefold(), item[1]["city"].casefold(), item[0],
    )):
        country = clinic["country"]
        history, visits = entity_history(data, ref, country)
        reports = history["report_refs"]
        fragments = {source_key(data, data.reports[report]) for report in reports}
        held = {case for report in reports for case in held_by_report[report]}
        domains = sorted({urlsplit(data.visits[visit]["url"]).hostname for visit in visits})
        plans = [
            link(f"{plan['id']} · {plan['checked_queries']}/{plan['planned_queries']}",
                 f"data/entity-plans/{plan['id']}.json")
            for plan in history["plans"]
        ]
        rows.append((
            country_flag(country), subject_name(clinic),
            str(len(fragments)), str(history["independent_operations"]), str(len(held)),
            ", ".join(md(domain) for domain in domains) or "—",
            ", ".join(plans) or "—", (history["last_checked_at"] or "—")[:10],
            str(len(history["open_followups"])),
        ))
    return [
        "", "### Каталог клиник", "",
        "Наблюдения считаются по отдельным фрагментам источников и включают сведения о филиалах и упоминания. "
        "Число независимых операций учитывает принятые эпизоды за весь журнал. "
        "У каждой версии плана показано число пройденных запросов из запланированных.", "",
        *table(("Страна", "Клиника (город)", "Наблюдения", "Независимые операции",
                "Эпизоды на сверке", "Домены источников", "Планы поиска",
                "Последняя попытка · UTC", "Открытые проверки"), rows),
    ]


def methodology_heading(config):
    return f"Версия методики **{md(config['version'])}**. Стадия **{STAGE_LABEL[config['stage']]}**."


def aggregate_rankings(config, snapshot, country_filter=None, min_score=None, scorecard_ids=None):
    lines = ["", "### Топ по сообщаемому результату", ""]
    subjects = defaultdict(list)
    for row in snapshot["subjects"]:
        base = ranking_score(config, row["baseline"])
        if (country_filter is None or row["country"] == country_filter) and (min_score is None or base >= min_score):
            subjects[row["country"], row["kind"]].append((row, base))
    if not subjects:
        lines.extend(("В выбранной выборке нет оценок для таблицы.", ""))
    else:
        for country, label in config["countries"].items():
            if not any((country, kind) in subjects for kind in KIND):
                continue
            lines.extend((f"#### {country_flag(country)} {md(label)}", ""))
            for kind, title in KIND.items():
                results = subjects.get((country, kind))
                if not results:
                    continue
                lines.extend((f"##### {title}", ""))
                results.sort(key=lambda pair: (-pair[1], -pair[0]["baseline"]["groups"],
                                               pair[0]["name"].casefold(), pair[0]["city"] or ""))
                rows = []
                for place, (row, base) in enumerate(results, 1):
                    strict = row["strict"]
                    label = subject_name(row)
                    if scorecard_ids is not None:
                        scorecard_id = scorecard_ids[row["country"], row["kind"], row["name"].casefold(),
                                                     (row["city"] or "").casefold()]
                        label = link(label, f"research/scorecards/{scorecard_id}.md")
                    coverage = f"{row['baseline']['groups']} · {row['baseline']['weight']}"
                    if scorecard_ids is not None:
                        coverage = link(coverage, f"research/scorecards/{scorecard_id}.md")
                    preliminary = (row["baseline"]["groups"] < config["strict_minimum_independent_groups"] or
                                   Decimal(row["baseline"]["weight"]) < config["strict_minimum_total_weight"])
                    early = row.get("followup", "mature") == "early"
                    score = f"{base:.1f}" + (" · ранний" if early else " · предварительно" if preliminary else "")
                    rows.append((str(place), label, score,
                                 f"{ranking_score(config, strict, strict=True):.1f}" if strict else "—",
                                 coverage))
                lines.extend((*table(("🏆", "Название", "Баллы", "Строгий сценарий",
                                      "Покрытие · группы / вес"), rows), ""))
    lines.extend((
        f"Срез на **{snapshot['as_of']} · UTC**, операции с **{snapshot['first_year']}** года.",
        "Баллы описывают собранные свидетельства. Прочерк означает, что строгий сценарий не прошёл порог. "
        "Предварительный балл основан на малой выборке. Ранний балл основан на наблюдениях 6–11 месяцев. "
        "Оба могут заметно измениться. "
        "Покрытие — число независимых групп и сумма их весов; это не доля всех пациентов и не полнота поиска. "
        "Если есть годовые данные, ранние результаты этой клиники или хирурга, включая отрицательные, "
        "в этот балл не входят. "
        "См. [формулу и ограничения](methodology/scoring.md).",
    ))
    return lines


def rankings(data, country_filter=None, tags=(), min_score=None, snapshot=None):
    config = data.config
    show_scores = config["stage"] in SCORED_STAGES
    require(min_score is None or show_scores, "outcome score filtering is available in pilot and ratings stages")
    as_of, first_year = reporting_period(data)
    accepted = {ref: case for ref, case in data.active_cases().items() if case["status"] == "accepted"}
    buckets = defaultdict(list)
    current_results = set()
    for (location, category, entity, aspect), contributions in outcomes(data, tags).items():
        if country_filter and location != country_filter:
            continue
        buckets[location, data.entities[entity]["kind"], category, aspect].append((entity, contributions))
        if aspect == "result":
            current_results.add((location, entity))
    country_rows = []
    for country in config["countries"]:
        if country_filter and country_filter != country:
            continue
        runs = [run for run in data.runs.values() if run["scope"]["country"] == country]
        urls = {visit["url"] for run in runs for visit in run.get("visits", [])}
        case_counts = Counter(case_period(case, first_year) for ref, case in accepted.items()
                              if data.runs[ref.split(":")[0]]["scope"]["country"] == country)
        country_rows.append((country_flag(country), str(len(urls)), str(case_counts["current"]),
                             str(case_counts["historical"]), str(case_counts["undated"])))

    description = [
        "Профили показывают разобранные свидетельства и отсортированы по названию.",
        "Число групп учитывает известные зависимости между случаями. См. [методику](methodology/scoring.md).",
        "На стадии рейтингов числовой балл появляется после достижения порогов расчёта.",
    ]
    headers = ("Категория", "Показатель", "Название", "Группы", "Домены источников", "Проверка · UTC", "Случаи")
    if show_scores:
        description = [
            "Баллы описывают собранные свидетельства. Порядок действует внутри страны, категории и показателя.",
            "Знак «—» означает, что данных недостаточно для балла. См. [формулу и ограничения](methodology/scoring.md).",
        ]
        headers = ("Категория", "Показатель", "Название", "Баллы", "Строгий сценарий",
                   "+ / ± / −", "Сумма весов", "Случаи")
    if config["stage"] == "draft":
        description = ["База готовится к пилоту. Проверенные случаи появятся здесь после сверки."]
    elif as_of:
        description.insert(0, f"**Срез на {as_of} · UTC**. Текущие таблицы включают операции с **{first_year}** года.")
    show_aggregate = snapshot is not None and not tags
    intro = aggregate_rankings(config, snapshot, country_filter, min_score) if show_aggregate else ["", *description, ""]
    lines = [
        methodology_heading(config),
        *intro,
        "### Покрытие по странам",
        "",
        *table(("Страна", "URL", "Случаи в срезе", "История", "Без года"), country_rows),
    ]
    if not tags and min_score is None:
        lines.extend(clinic_catalog(data, country_filter))
    categories = category_labels(config)
    if tags:
        lines.extend(("", "Фильтр по всем выбранным признакам · " + ", ".join(md(categories[tag]) for tag in tags)))
        categories = {"all": "Выбранные признаки"}
    if min_score is not None:
        lines.extend(("", f"Минимальный балл по сообщаемому результату · {min_score}."))
    empty_message = ("По выбранному порогу подходящих строк нет." if min_score is not None
                     else "В текущем срезе пока нет результатов для таблицы.")
    history = (list(archive_rows(data, accepted, first_year, country_filter, tags, current_results))
               if min_score is None else [])
    if not buckets and not show_aggregate:
        lines.extend(("", "### Клиники и хирурги", "", empty_message))
    latest_confirmed = {}
    for visit in data.visits.values():
        if visit.get("verdict") == "same":
            key = visit_key(visit)
            latest_confirmed[key] = max(latest_confirmed.get(key, ""), visit["at"])
    current_countries = {key[0] for key in buckets}
    for country, label in config["countries"].items():
        if country not in current_countries:
            continue
        lines.extend(("", f"### {md(label)}"))
        for kind, kind_label in KIND.items():
            rows = []
            for tag, tag_label in categories.items():
                for aspect, aspect_info in config["aspects"].items():
                    if min_score is not None and aspect != "result":
                        continue
                    candidates = []
                    for entity, contributions in buckets.get((country, kind, tag, aspect), ()):
                        baseline = summarize(data, contributions, "baseline")
                        if min_score is not None and (baseline.score is None or baseline.score < min_score):
                            continue
                        candidates.append((entity, baseline, contributions))
                    candidates.sort(key=lambda pair: (
                        (pair[1].score is None, -(pair[1].score or 0), -pair[1].count) if show_scores else (),
                        data.entities[pair[0]]["name"].casefold(), pair[0],
                    ))
                    for entity, baseline, contributions in candidates:
                        refs = [entry.case_ref for entry in contributions]
                        evidence = case_links(refs)
                        if show_scores:
                            strict = summarize(data, contributions, "strict")
                            if aspect == "result" and not any((data.reports[ref]["followup_months"] or 0) >= 12
                                                               for c in contributions for ref in c.reports):
                                strict = replace(strict, score=None)
                            metrics = (score_text(baseline), score_text(strict),
                                       f"{baseline.positive} / {baseline.mixed} / {baseline.negative}",
                                       f"{baseline.weight:.2f}")
                        else:
                            metrics = (str(baseline.count), *source_coverage(data, contributions, latest_confirmed))
                        rows.append((md(tag_label), md(aspect_info["label"]), subject_name(data.entities[entity]),
                                     *metrics, evidence))
            lines.extend(("", f"#### {kind_label}", ""))
            if rows:
                lines.extend(table(headers, rows))
            else:
                lines.append(empty_message)
    if history:
        lines.extend(("", "### История и случаи без года", "",
                      "Карточки сохраняют сведения о прежней практике и случаях с неизвестной датой операции.", "",
                      *table(("Страна", "Клиника или хирург", "Год операции", "Текущий результат", "Карточки"), history)))
    return "\n".join(lines)


def coverage(data):
    lines = [
        "# Журнал покрытия", "",
        "Автоматически собран из [журналов прогонов](data/runs). Время указано в UTC.", "",
    ]
    if not data.runs:
        return "\n".join([*lines, "Прогонов пока нет.", ""])
    pending = pending_followups(data)
    if pending:
        rows = []
        for ref, reason in sorted(pending.items()):
            visit = data.visits[ref]
            run_id = ref.split(":")[0]
            rows.append((md(data.runs[run_id]["scope"]["country"]), link(ref, f"data/runs/{run_id}.json"),
                         link(visit["url"], visit["url"]), md(visit["coverage"]), md(reason)))
        lines.extend(("## Открытые проверки первоисточников", "",
                      *table(("Страна", "Визит", "URL", "Сегмент", "Причина"), rows), ""))
    for ref, run in sorted(data.runs.items(), key=lambda entry: (entry[1]["provenance"]["started_at"], entry[0]),
                           reverse=True):
        meta = run["provenance"]
        scope = run["scope"]
        lines.extend([
            f"## {ref}", "",
            f"{link('Запись прогона', f'data/runs/{ref}.json')} · {md(run['mode'])} · "
            f"{md(scope['country'])} · {md(scope['from'])} … {md(scope['through'])} · {md(scope['focus'])}", "",
            f"{md(meta['started_at'])} … {md(meta['finished_at'])} · оператор **{md(meta['operator'])}** · "
            f"{md(meta['agent'])} / {md(meta['model'])} · сеанс {md(meta['session'])} · "
            f"протокол {md(meta['protocol'])} · база `{meta['base_commit'][:12]}`", "",
        ])
        if meta.get("workspace") == "modified":
            lines.extend(("В рабочей копии были изменения относительно базового коммита.", ""))
        elif "progress" in run and "workspace" not in meta:
            lines.extend(("Состояние рабочей копии в пакете не зафиксировано.", ""))
        if "progress" in run:
            progress = run["progress"]
            status = "Частичный проход по выдаче" if progress["status"] == "partial" else "Просмотр выдачи завершён"
            lines.extend((f"**{status}.** {md(progress['reason'])}", ""))
            if progress.get("examined"):
                counts = ", ".join(f"{md(data.config['categories'][tag])} · {count}"
                                   for tag, count in sorted(progress["examined"].items()))
                structured = "positions" in run["queries"][0]
                label = ("Позиции по подробному журналу участка" if structured
                         else "Позиции со слов агента, без журнала отдельных результатов")
                lines.extend((f"{label} · {counts}.", ""))
            if progress["next"] is not None:
                lines.extend((f"Продолжение · {md(progress['next'])}", ""))
        queries = run.get("queries", [])
        if queries:
            rows = [
                (md(query["at"]), md(query["resource"]), md(query["language"]), md(query["text"]),
                 md(query["sort"]), str(query["depth"]), md(query["status"])) for query in queries
            ]
            lines.extend(table(("Время", "Где", "Язык", "Запрос", "Сортировка", "Просмотрено", "Итог"), rows))
            lines.append("")
        visits = run.get("visits", [])
        if visits:
            rows = [
                (md(visit["at"]), link(visit["url"], visit["url"]), md(visit["coverage"]), ACCESS[visit["status"]],
                 md(visit["note"]), md(visit.get("previous", "—")), VERDICTS.get(visit.get("verdict"), "—"))
                for visit in visits
            ]
            lines.extend(table(("Время", "URL", "Страницы или фрагмент", "Доступ", "Заметка",
                                "Предыдущий визит", "Перепроверка"), rows))
            lines.append("")
    return "\n".join(lines)


def report_link(data, ref):
    report = data.reports[ref]
    url = data.visits[report["visit"]]["url"]
    if "video" in report:
        url += f"&t={report['video']['from_seconds']}s"
    elif report["locator"].startswith("#"):
        url += "#" + quote(report["locator"][1:], safe="-_.:")
    return link(report["locator"], url)


def evidence(data):
    lines = ["# Карточки разобранных случаев", "",
             "Ссылки в таблицах ведут к проверенному выводу и его источникам.", ""]
    active_cases = data.active_cases()
    counts = Counter(case["status"] for case in active_cases.values())
    lines.extend([f"Принято {counts['accepted']} · на проверке {counts['hold']} · исключено {counts['excluded']}.", ""])
    stale = stale_reports(data)
    _, first_year = reporting_period(data)
    for ref, case in sorted(active_cases.items()):
        if case["status"] != "accepted":
            continue
        run_id = ref.split(":")[0]
        lines.extend([
            f'<a name="{anchor(ref)}"></a>', f"## {md(ref)}", "",
            f"{link('Решение', f'data/runs/{run_id}.json')} · {md(data.runs[run_id]['scope']['country'])} · "
            f"год операции {case['procedure_year'] or 'неизвестен'} · "
            f"{PERIOD_LABEL[case_period(case, first_year)]} · "
            + (", ".join(md(data.config["categories"][tag]) for tag in case["tags"]) or "Категория неизвестна"),
            "", md(case["reason"]), "",
        ])
        for conclusion in case["conclusions"]:
            entity = data.entities[data.entity_id(conclusion["entity"])]
            aspect = data.config["aspects"][conclusion["aspect"]]["label"]
            status = " · ожидает повторной сверки" if stale.intersection(conclusion["supports"]) else ""
            lines.append(f"- **{md(entity['name'])} · {md(aspect)}.** "
                         f"{DIRECTIONS[conclusion['direction']]}{status}. {md(conclusion['reason'])}")
            for support in conclusion["supports"]:
                report = data.reports[support]
                publication = report["published_on"] or "дата неизвестна"
                duration = report["followup_months"]
                followup = "срок неизвестен" if duration is None else f"{duration} мес."
                detail = (f"  - {report_link(data, support)} · {md(publication)} · {md(report['language'])} · "
                          f"{followup}. {md(report['summary'])}")
                if "video" in report:
                    video = report["video"]
                    analysis = []
                    if video["track"] != "audio":
                        analysis.append("прочитаны субтитры")
                    if video["verified_audio"]:
                        analysis.append("проверен звук")
                    if video.get("verified_visual"):
                        analysis.append("просмотрены кадры")
                    detail += f" Проверка видео · {', '.join(analysis) or 'сведения отсутствуют'}."
                if "price" in report:
                    price = report["price"]
                    published_price = [f"{PRICE_KIND[price['kind']]} {price['amount']} {price['currency']}"]
                    if price.get("as_of"):
                        published_price.append(price["as_of"])
                    if price.get("grafts"):
                        published_price.append(f"{price['grafts']} графтов")
                    detail += f" {' · '.join(published_price)}. {md(price['included'])}"
                lines.append(detail)
        lines.append("")
    if data.case_replacements:
        lines.extend(("## Заменённые решения", ""))
        for ref, replacements in sorted(data.case_replacements.items()):
            links = []
            for new in replacements:
                archived_or_published = new in data.case_replacements or active_cases[new]["status"] == "accepted"
                target = f"#{anchor(new)}" if archived_or_published else f"data/runs/{new.split(':')[0]}.json"
                links.append(link(new, target))
            original = link(ref, f"data/runs/{ref.split(':')[0]}.json")
            lines.append(f'- <a name="{anchor(ref)}"></a> {original} → ' + ", ".join(links))
        lines.append("")
    return "\n".join(lines)


def risks(data):
    lines = [
        "# Реестр подтверждённых рисков", "",
        "Здесь публикуются именные решения по [правилам редакционной проверки](methodology/publication.md).", "",
    ]
    alerts = data.active_alerts()
    rows = []
    stale = stale_reports(data)
    for ref, alert in sorted(alerts.items()):
        entity = data.entities[data.entity_id(alert["entity"])]
        report = data.reports[alert["source"]]
        visit = data.visits[report["visit"]]
        status = "uncertain" if alert["source"] in stale else alert["status"]
        rows.append((md(entity["name"]), md(data.runs[ref.split(":")[0]]["scope"]["country"]),
                     ALERT_KIND[alert["kind"]], ALERT_STATUS[status], md(report["published_on"]),
                     md(visit["at"][:10]), md(alert["reason"]), report_link(data, alert["source"])))
    if rows:
        lines.extend(table(("Субъект", "Страна", "Класс", "Статус", "Дата документа", "Проверено",
                            "Основание", "Документ"), rows))
    else:
        lines.append("Записей пока нет.")
    if data.retired_alerts:
        lines.extend(("", "## Снятые и заменённые записи", ""))
        for ref, run_id in sorted(data.retired_alerts.items()):
            original = link(ref, f"data/runs/{ref.split(':')[0]}.json")
            correction = link("Пакет пересмотра", f"data/runs/{run_id}.json")
            lines.append(f"- {original} · {correction}")
    return "\n".join([*lines, ""])


def render(data, root: Path, check=False, snapshot=None, scorecards=None):
    path = root / "README.md"
    readme = path.read_text(encoding="utf-8")
    require(readme.count(START) == readme.count(END) == 1 and readme.index(START) < readme.index(END),
            "README must contain one ordered pair of research markers")
    before = readme.split(START, 1)[0]
    after = readme.split(END, 1)[1]
    scorecard_ids = None
    card_files = {}
    if scorecards is not None:
        from .scorecards import render_scorecards
        card_files = render_scorecards(scorecards, snapshot, data.config)
        scorecard_ids = {
            (card["country"], card["kind"], card["name"].casefold(), (card["city"] or "").casefold()): card["id"]
            for card in scorecards["subjects"]
        }
    content = (rankings(data) if snapshot is None else "\n".join(
        [methodology_heading(data.config), *aggregate_rankings(data.config, snapshot, scorecard_ids=scorecard_ids)],
    ).rstrip())
    expected = {
        path: f"{before}{START}\n\n{content}\n\n{END}{after}",
        root / "COVERAGE.md": coverage(data),
        root / "EVIDENCE.md": evidence(data),
        root / "RISKS.md": risks(data),
    }
    expected.update({root / path: content for path, content in card_files.items()})
    changed = [file for file, content in expected.items()
               if not file.exists() or file.read_text(encoding="utf-8") != content]
    if check:
        require(not changed, "outdated generated files: " + ", ".join(file.name for file in changed))
    else:
        for file in changed:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(expected[file], encoding="utf-8")
    return [file.name for file in changed]
