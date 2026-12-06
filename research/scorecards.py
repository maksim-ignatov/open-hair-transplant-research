"""Validate and render the public, source-free breakdown behind ranking rows."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from .aggregate import ranking_score
from .model import canonical_url, choices, keys, read_json, require, value


DIRECTIONS = {"positive": "Положительное", "mixed": "Смешанное", "negative": "Отрицательное"}


def md(text):
    return str(text).replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def table(headers, rows):
    return ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
            *("| " + " | ".join(row) + " |" for row in rows)]


ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
WEIGHT = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
PUBLIC_TEXT = re.compile(r"https?://|www\.|[\w.+-]+@[\w.-]+", re.IGNORECASE)


def _identity(subject):
    return (subject["country"], subject["kind"], subject["name"].casefold(),
            (subject["city"] or "").casefold())


def validate_scorecards(cards, snapshot, config):
    keys(cards, "schema subjects")
    require(type(cards["schema"]) is int and cards["schema"] == 1,
            "unsupported scorecards schema")
    indexed = {}
    ids = set()
    audit_ids = set()
    for card in cards["subjects"]:
        keys(card, "country kind name city id groups", "unscored")
        choices(card["country"], config["countries"])
        choices(card["kind"], {"clinic", "surgeon"})
        value(card["name"])
        if card["kind"] == "clinic":
            value(card["city"])
        else:
            require(card["city"] is None, "surgeon scorecards are grouped by country of operation")
        identity = _identity(card)
        require(identity not in indexed, "duplicate scorecard subject")
        value(card["id"], ID)
        require(card["id"] not in ids, "duplicate scorecard page id")
        ids.add(card["id"])
        group_total = Decimal("0")
        signed_total = Decimal("0")
        groups = card["groups"]
        require(isinstance(groups, list) and groups, "scorecard needs at least one group")
        unscored = card.get("unscored", [])
        require(isinstance(unscored, list), "unscored observations must be a list")
        for observation in unscored:
            keys(observation, "finding reason source_label source_url")
            for field in ("finding", "reason", "source_label"):
                value(observation[field])
                require(not PUBLIC_TEXT.search(observation[field]),
                        "unscored descriptions must not contain links or contact details")
            canonical_url(observation["source_url"])
        for group in groups:
            keys(group, "direction weight", "audit")
            require(group["direction"] in DIRECTIONS, "invalid scorecard direction")
            try:
                weight = Decimal(value(group["weight"], WEIGHT))
            except InvalidOperation as error:
                raise ValueError("invalid scorecard weight") from error
            require(Decimal("0") < weight <= Decimal("1"), "scorecard group weight must be in (0, 1]")
            group_total += weight
            signed_total += weight * {"positive": 1, "mixed": 0, "negative": -1}[group["direction"]]
            require("audit" in group, "every group needs a linked public audit")
            if "audit" in group:
                audit = group["audit"]
                keys(audit, "id finding interpretation weight_class limitations", "sources source_status")
                value(audit["id"], ID)
                require(audit["id"] not in audit_ids, "duplicate public group audit id")
                audit_ids.add(audit["id"])
                for field in ("finding", "interpretation", "weight_class", "limitations"):
                    value(audit[field])
                    require(not PUBLIC_TEXT.search(audit[field]),
                            "public group audits must not contain links or contact details")
                require(audit["weight_class"] in config["weights"]["baseline"],
                        "unknown scorecard weight class")
                require(isinstance(audit.get("sources"), list) and audit["sources"],
                        "every group needs a primary source")
                value(audit.get("source_status"))
                for source in audit.get("sources", []):
                    keys(source, "label url")
                    value(source["label"])
                    require(not PUBLIC_TEXT.search(source["label"]), "invalid source label")
                    canonical_url(source["url"])
        indexed[identity] = (card, group_total, signed_total)

    ranking_rows = {_identity(row): row for row in snapshot["subjects"]}
    require(indexed.keys() == ranking_rows.keys(),
            "scorecards must cover exactly the published ranking subjects")
    for identity, (card, weight, signed) in indexed.items():
        row = ranking_rows[identity]
        baseline = row["baseline"]
        require(len(card["groups"]) == baseline["groups"],
                f"scorecard group count differs from ranking: {card['name']}")
        require(weight == Decimal(baseline["weight"]) and signed == Decimal(baseline["signed_weight"]),
                f"scorecard weights differ from ranking: {card['name']}")
        if row["strict"] is not None:
            ranking_score(config, row["strict"], strict=True)


def read_scorecards(path, snapshot, config):
    require(path.exists(), "ratings require data/scorecards.json")
    cards = read_json(path)
    validate_scorecards(cards, snapshot, config)
    return cards


def render_scorecards(cards, snapshot, config):
    validate_scorecards(cards, snapshot, config)
    ranking_rows = {_identity(row): row for row in snapshot["subjects"]}
    result = {}
    for card in cards["subjects"]:
        row = ranking_rows[_identity(card)]
        group_rows = [
            ((f"[Группа {index}](<../group-audits/{group['audit']['id']}.md>)"
              if "audit" in group else f"Группа {index}"),
             DIRECTIONS[group["direction"]], group["weight"])
            for index, group in enumerate(card["groups"], 1)
        ]
        group_intro = "Анонимные независимые группы, вошедшие в базовый расчёт. "
        if any("audit" in group for group in card["groups"]):
            group_intro += "Нажмите на ссылку группы, чтобы открыть разбор основания, веса и ограничений. "
        group_intro += "Связанные сообщения об одной операции объединяются и не увеличивают число групп."
        lines = [
            f"# {md(card['name'])} · разбор балла", "",
            f"Страна операции: **{md(config['countries'][card['country']])}**. "
            f"Тип: **{('клиника' if card['kind'] == 'clinic' else 'хирург')}**."
            + (f" Город: **{md(card['city'])}**." if card["city"] else ""), "",
            group_intro, "",
            *table(("Группа", "Направление", "Вес"), group_rows), "",
            f"**Итого:** {row['baseline']['groups']} групп · вес "
            f"{row['baseline']['weight']} · знаковый вес {row['baseline']['signed_weight']} · "
            f"базовый балл {ranking_score(config, row['baseline']):.1f}.", "",
        ]
        strict = row["strict"]
        if row.get("followup", "mature") == "early":
            lines.append("**Ранний результат:** наблюдение 6–11 месяцев; балл может измениться. Годовой итог пока недоступен.")
        elif (row["baseline"]["groups"] < config["strict_minimum_independent_groups"] or
              Decimal(row["baseline"]["weight"]) < config["strict_minimum_total_weight"]):
            lines.append("**Предварительный результат:** малая выборка; балл может существенно измениться.")
        if strict is None:
            lines.append("Строгий сценарий не прошёл установленный порог выборки.")
        else:
            lines.append(
                f"**Строгий сценарий:** {strict['groups']} групп · вес {strict['weight']} · "
                f"знаковый вес {strict['signed_weight']} · балл {ranking_score(config, strict, strict=True):.1f}."
            )
        if card.get("unscored"):
            lines.extend(("", "## Другие сообщения на проверке", "",
                          "Эти сообщения пока не включены в балл и число групп.", ""))
            for observation in card["unscored"]:
                lines.append(f"- {md(observation['finding'])} {md(observation['reason'])} "
                             f"[{md(observation['source_label'])}](<{observation['source_url']}>).")
        lines.extend((
            "", "Разборы групп содержат ссылки на первичные источники и ограничения их проверки. "
            "Рабочие пакеты и решения сверки хранятся в исследовательском пилоте.",
            *(("", "При наличии годовых результатов ранние результаты, в том числе отрицательные, "
               "в этот расчёт не входят.") if row.get("followup", "mature") == "mature" else ()),
            "", f"Формула, веса классов и пороги описаны в [методике](../../methodology/scoring.md).", "",
        ))
        result[Path("research/scorecards") / f"{card['id']}.md"] = "\n".join(lines)
        for index, group in enumerate(card["groups"], 1):
            if "audit" not in group:
                continue
            audit = group["audit"]
            audit_lines = [
                f"# {md(card['name'])} · группа {index}", "",
                "## Что установлено", "", md(audit["finding"]), "",
                f"## Почему направление {DIRECTIONS[group['direction']].lower()}", "",
                md(audit["interpretation"]), "",
                "## Вес", "",
                f"Базовый вес **{group['weight']}** · класс `{md(audit['weight_class'])}`. "
                f"См. [конфигурацию весов](../../data/methodology.json) и "
                f"[формулу](../../methodology/scoring.md).", "",
                "## Ограничения", "", md(audit["limitations"]), "",
                f"Вернуться к [сводному разбору {md(card['name'])}](../scorecards/{card['id']}.md).", "",
                "## Источник и перепроверка", "",
                *(f"- [{md(source['label'])}](<{source['url']}>)" for source in audit.get("sources", [])),
                "", md(audit.get("source_status", "Первичный источник хранится в пилоте.")), "",
                "CI проверяет структуру данных, но не посещает первоисточники. Ручная перепроверка "
                "выполняется по процедуре [recheck](../../methodology/modes/recheck.md).", "",
            ]
            result[Path("research/group-audits") / f"{audit['id']}.md"] = "\n".join(audit_lines)
    return result
