"""Validate and render the public, source-free breakdown behind ranking rows."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from .aggregate import ranking_score
from .model import choices, keys, read_json, require, value


DIRECTIONS = {"positive": "Положительное", "mixed": "Смешанное", "negative": "Отрицательное"}


def md(text):
    return str(text).replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def table(headers, rows):
    return ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |",
            *("| " + " | ".join(row) + " |" for row in rows)]


ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
WEIGHT = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


def _identity(subject):
    return (subject["country"], subject["kind"], subject["name"].casefold(),
            (subject["city"] or "").casefold())


def validate_scorecards(cards, snapshot, config):
    keys(cards, "schema subjects")
    require(type(cards["schema"]) is int and cards["schema"] == 1,
            "unsupported scorecards schema")
    indexed = {}
    ids = set()
    for card in cards["subjects"]:
        keys(card, "country kind name city id groups")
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
        for group in groups:
            keys(group, "direction weight")
            require(group["direction"] in DIRECTIONS, "invalid scorecard direction")
            try:
                weight = Decimal(value(group["weight"], WEIGHT))
            except InvalidOperation as error:
                raise ValueError("invalid scorecard weight") from error
            require(Decimal("0") < weight <= Decimal("1"), "scorecard group weight must be in (0, 1]")
            group_total += weight
            signed_total += weight * {"positive": 1, "mixed": 0, "negative": -1}[group["direction"]]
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
            ranking_score(config, row["strict"])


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
            (f"Группа {index}", DIRECTIONS[group["direction"]], group["weight"])
            for index, group in enumerate(card["groups"], 1)
        ]
        lines = [
            f"# {md(card['name'])} · разбор балла", "",
            f"Страна операции: **{md(config['countries'][card['country']])}**. "
            f"Тип: **{('клиника' if card['kind'] == 'clinic' else 'хирург')}**. "
            + (f"Город: **{md(card['city'])}**." if card["city"] else ""), "",
            "Анонимные независимые группы, вошедшие в базовый расчёт. "
            "Связанные сообщения об одной операции объединяются и не увеличивают число групп.", "",
            *table(("Группа", "Направление", "Вес"), group_rows), "",
            f"**Итого:** {row['baseline']['groups']} групп · вес "
            f"{row['baseline']['weight']} · знаковый вес {row['baseline']['signed_weight']} · "
            f"базовый балл {ranking_score(config, row['baseline']):.1f}.", "",
        ]
        strict = row["strict"]
        if strict is None:
            lines.append("Строгий сценарий не прошёл установленный порог выборки.")
        else:
            lines.append(
                f"**Строгий сценарий:** {strict['groups']} групп · вес {strict['weight']} · "
                f"знаковый вес {strict['signed_weight']} · балл {ranking_score(config, strict):.1f}."
            )
        lines.extend((
            "", "Направления и веса показаны без имён, дат, площадок и ссылок на авторов. "
            "Первичные дневники и материалы проверки находятся в закрытом исследовательском пилоте.",
            "", f"Формула, веса классов и пороги описаны в [методике](../../methodology/scoring.md).", "",
        ))
        result[Path("research/scorecards") / f"{card['id']}.md"] = "\n".join(lines)
    return result
