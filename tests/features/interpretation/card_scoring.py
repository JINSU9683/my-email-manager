"""저장 카드의 오프라인 평가. 예외와 결과에는 자료의 글을 넣지 않는다.

카드는 summary/state/mails/items, 문항은 mail_ids/must_contain 구조다.
눈 보정 JSON: {"version": 1, "decision": {"스레드코드": 맞은수}, "change": {...}}.
최종 맞은 수는 0~min(정답 수, 출력 수). adjusted는 자동값과 차이의 절댓값 합이다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from mailmgr.features.interpretation.domain.thread_card import KINDS, ROLES
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer
from mailmgr.features.search.domain.grams import NOUN_POS

Row = Mapping[str, Any]
ITEM_KEYS = {"decision": "decisions", "change": "changes", "result": "results", "action": "action_items"}
NON_BODY_LOCATIONS = ("image", "attachment")
STAGES = (
    "thread_card",
    "thread_card_detail",
    "mail_interpretation",
    "attachment_description",
    "image_text",
    "image_summary",
)


@dataclass(frozen=True)
class Gold:
    cards: tuple[dict[str, Any], ...]
    states: dict[str, str]


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def load_gold(path: Path) -> Gold:
    """배포본 형식을 검사한다. 30/93 같은 표본 크기는 샘플 시험에서 확인한다."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if type(payload["version"]) is not int or payload["version"] not in (1, 2):
            raise ValueError
        cards, states = payload["cards"], payload["states"]
        if not isinstance(cards, list) or not isinstance(states, dict):
            raise ValueError
        if any(not _text(k) or v not in ("open", "resolved") for k, v in states.items()):
            raise ValueError
        seen = set()
        for card in cards:
            thread = card["thread"]
            if not _text(thread) or thread in seen or card["state"] != states.get(thread):
                raise ValueError
            seen.add(thread)
            # note는 일부 카드에만 있다(배포본 30개 중 6개). 없으면 빈 메모로 본다.
            if type(card["hard"]) is not bool or not isinstance(card.get("note", ""), str):
                raise ValueError
            roles = card["roles"]
            if not isinstance(roles, dict) or not roles:
                raise ValueError
            if any(not _text(mid) or role not in ROLES for mid, role in roles.items()):
                raise ValueError
            for kind in ("decision", "change", "action"):
                rows = card[ITEM_KEYS[kind]]
                if not isinstance(rows, list):
                    raise ValueError
                for row in rows:
                    if not _text(row["text"]) or row["message_id"] not in roles:
                        raise ValueError
                    if row.get("location", "new_body") not in ("new_body", *NON_BODY_LOCATIONS):
                        raise ValueError
                    if kind == "action" and (
                        row["state"] not in ("open", "done", "unknown")
                        or not isinstance(row["owner"], str)
                        or not isinstance(row["due"], str)
                    ):
                        raise ValueError
        return Gold(tuple(cards), states)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("gold_invalid") from None


@lru_cache(maxsize=1)
def _tokenizer() -> KiwiTokenizer:
    # 검색의 교체 가능한 전역 tokenizer 대신 같은 구현의 독립 인스턴스를 쓴다.
    return KiwiTokenizer()


def _nouns(text: str) -> set[str]:
    return {form.casefold() for form, tag in _tokenizer().analyze(text) if tag in NOUN_POS}


def matched_pairs(gold: Sequence[Row], got: Sequence[Row]) -> list[tuple[int, int]]:
    """한 카드의 한 종류 항목을 NNG/NNP 집합 Jaccard >= 0.3으로 최대 일대일 맞춤한다."""
    left, right = [_nouns(r["text"]) for r in gold], [_nouns(r["text"]) for r in got]
    edges: list[list[int]] = []
    for gold_nouns in left:
        candidates = []
        for j, got_nouns in enumerate(right):
            union = gold_nouns | got_nouns
            overlap = len(gold_nouns & got_nouns) / len(union) if union else 0.0
            if overlap >= 0.3:
                candidates.append((j, overlap))
        edges.append([j for j, _ in sorted(candidates, key=lambda pair: -pair[1])])
    matches: dict[int, int] = {}

    def augment(i: int, visited: set[int]) -> bool:
        for j in edges[i]:
            if j in visited:
                continue
            visited.add(j)
            if j not in matches or augment(matches[j], visited):
                matches[j] = i
                return True
        return False

    for i in range(len(gold)):
        augment(i, set())
    return sorted((i, j) for j, i in matches.items())


def match_items(gold: Sequence[Row], got: Sequence[Row]) -> tuple[int, int, int]:
    return len(matched_pairs(gold, got)), len(gold), len(got)


def _ratio(numerator: int | float, denominator: int | float) -> float:
    return numerator / denominator if denominator else 0.0


def precision_recall(counts: tuple[int, int, int]) -> tuple[float, float]:
    matched, expected, produced = counts
    return _ratio(matched, produced), _ratio(matched, expected)


def state_confusion(gold: Mapping[Any, str], got: Mapping[Any, str]) -> dict[str, int]:
    return {
        "open_as_open": sum(v == "open" and got.get(k) == "open" for k, v in gold.items()),
        "open_total": sum(v == "open" for v in gold.values()),
        "resolved_as_open": sum(v == "resolved" and got.get(k) == "open" for k, v in gold.items()),
        "resolved_total": sum(v == "resolved" for v in gold.values()),
        "unknown": sum(got.get(k, "unknown") == "unknown" for k in gold),
    }


def answer_coverage(
    questions: Sequence[Row], cards: Sequence[Row], *, kinds: Sequence[str] = KINDS
) -> dict[str, float]:
    """관련 카드의 문자열 포함 비율을 문항마다 구한 뒤 산술평균한다(문항 가중치 동일)."""
    indexed: dict[int, list[Row]] = {}
    for card in cards:
        for mail in card["mails"]:
            indexed.setdefault(mail["mail_id"], []).append(card)
    citable = guidance = 0.0
    count = 0
    for question in questions:
        ids, must = set(question["mail_ids"]), question.get("must_contain")
        if not ids or not must or not ids <= indexed.keys():
            continue
        related = {id(card): card for mid in ids for card in indexed[mid]}.values()
        citations, hints = [], []
        for card in related:
            for row in card["items"]:
                if row["kind"] in kinds:
                    citations.extend((row["text"], row["quote"]))
                    if row["kind"] == "action":
                        citations.append(row.get("state_quote", ""))
            hints.append(card["summary"])
            hints.extend(mail["line"] for mail in card["mails"])
        # 필드 경계를 이어 붙여 가짜 문자열 일치를 만들지 않는다.
        citable += sum(any(str(s) in text for text in citations) for s in must) / len(must)
        guidance += sum(any(str(s) in text for text in citations + hints) for s in must) / len(must)
        count += 1
    return {"citable": _ratio(citable, count), "with_guidance": _ratio(guidance, count), "questions": count}


def sample_mapping(path: Path, conn: sqlite3.Connection) -> tuple[dict[str, int], dict[str, int]]:
    """load_qa_file와 동일: 대소문자 무시, 실제 메일 우선, 같은 종류면 작은 DB 번호 우선."""
    messages = [
        json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()
    ]
    stored = {
        (r[1] or "").strip().casefold(): int(r[0])
        for r in conn.execute("SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC")
        if r[1]
    }
    mapping = {
        row["id"]: stored[row["internet_message_id"].strip().casefold()]
        for row in messages
        if row["internet_message_id"].strip().casefold() in stored
    }
    starters: dict[str, dict[str, Any]] = {}
    for row in messages:
        key = row["thread_id"]
        when = datetime.fromisoformat(row["sent_at"].replace("Z", "+00:00"))
        if key not in starters or when < datetime.fromisoformat(
            starters[key]["sent_at"].replace("Z", "+00:00")
        ):
            starters[key] = row
    threads = {}
    for key, row in starters.items():
        if row["id"] not in mapping:
            continue
        member = conn.execute(
            "SELECT thread_id FROM thread_member WHERE mail_id=?", (mapping[row["id"]],)
        ).fetchone()
        if member is not None:
            threads[key] = int(member[0])
    return mapping, threads


def load_questions(paths: Sequence[Path], conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """QA 기능을 import하지 않고 배포본 문항을 동일한 메일 번호 규칙으로 읽는다."""
    result = []
    stored = {
        (r[1] or "").strip().casefold(): int(r[0])
        for r in conn.execute("SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC")
        if r[1]
    }
    for path in paths:
        mapping, _ = sample_mapping(path.parent / "messages.jsonl", conn)
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, list):
            raise ValueError("questions_invalid")
        for question in payload:
            turns = question["turns"] if question["type"] == "followup" else [question]
            for turn in turns:
                ids = []
                for evidence in turn.get("evidence", []):
                    mid = evidence["message_id"]
                    resolved = mapping.get(mid, stored.get(mid.strip().casefold()))
                    if resolved is None:
                        raise ValueError("questions_invalid")
                    ids.append(resolved)
                result.append({"mail_ids": ids, "must_contain": turn.get("must_contain")})
    return result


def stored_cards(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    def rows(sql: str) -> list[dict[str, Any]]:
        cursor = conn.execute(sql)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor]

    cards = {row["thread_id"]: row | {"mails": [], "items": []} for row in rows("SELECT * FROM thread_card")}
    for row in rows("SELECT * FROM thread_card_mail ORDER BY thread_id,mail_id"):
        cards[row["thread_id"]]["mails"].append(row)
    for row in rows("SELECT * FROM thread_card_item ORDER BY thread_id,seq"):
        cards[row["thread_id"]]["items"].append(row | {"message_id": row["mail_id"]})
    return cards


def evaluate_cards(
    conn: sqlite3.Connection,
    gold: Gold,
    mapping: Mapping[str, int],
    threads: Mapping[str, int],
    questions: Sequence[Row],
    adjustments: Row | None = None,
) -> dict[str, Any]:
    """저장소 스레드 입력 안의 정답을 센다. 누락·실패 카드는 빈 출력/불명으로 채점한다."""
    if not gold.states.keys() <= threads.keys():
        raise ValueError("mapping_incomplete")
    cards = stored_cards(conn)
    done = {tid: card for tid, card in cards.items() if card["status"] == "done"}
    adjustments = adjustments or {"version": 1}
    if adjustments.get("version") != 1 or set(adjustments) - {"version", "decision", "change"}:
        raise ValueError("adjustment_invalid")
    gold_threads = {card["thread"] for card in gold.cards}
    for kind in ("decision", "change"):
        values = adjustments.get(kind, {})
        if not isinstance(values, dict) or set(values) - gold_threads:
            raise ValueError("adjustment_invalid")
    totals = {kind: [0, 0, 0] for kind in ("decision", "change", "action")}
    excluded = dict.fromkeys((*totals, "roles"), 0)
    excluded_location = dict.fromkeys(totals, 0)
    adjusted = {"decision": 0, "change": 0}
    role_right = role_total = action_right = action_total = 0
    for expected in gold.cards:
        thread_id = threads[expected["thread"]]
        members = {
            mail_id
            for (mail_id,) in conn.execute(
                "SELECT mail_id FROM thread_member WHERE thread_id=?", (thread_id,)
            )
        }
        card = done.get(thread_id, {"mails": [], "items": []})
        roles = {row["mail_id"]: row["role"] for row in card["mails"]}
        for mid, role in expected["roles"].items():
            mail_id = mapping.get(mid)
            if mail_id not in members:
                excluded["roles"] += 1
                continue
            role_right += roles.get(mail_id) == role
            role_total += 1
        for kind in totals:
            gold_items = []
            for row in expected[ITEM_KEYS[kind]]:
                if mapping.get(row["message_id"]) not in members:
                    excluded[kind] += 1
                elif row.get("location") in NON_BODY_LOCATIONS:
                    excluded_location[kind] += 1
                else:
                    gold_items.append(row)
            got_items = [row for row in card["items"] if row["kind"] == kind]
            pairs = matched_pairs(gold_items, got_items)
            matched = len(pairs)
            if kind in adjusted and expected["thread"] in adjustments.get(kind, {}):
                corrected = adjustments[kind][expected["thread"]]
                if type(corrected) is not int or not 0 <= corrected <= min(len(gold_items), len(got_items)):
                    raise ValueError("adjustment_invalid")
                adjusted[kind] += abs(corrected - matched)
                matched = corrected
            for i, value in enumerate((matched, len(gold_items), len(got_items))):
                totals[kind][i] += value
            if kind == "action":
                action_right += sum(gold_items[i]["state"] == got_items[j]["item_state"] for i, j in pairs)
                action_total += len(pairs)
    counts = {
        # 옛 규칙 카드를 보존한 채 재생성이 실패했어도 마지막 시도는 모델 카드다.
        "llm": sum(card["method"] == "llm" or card["failed_hash"] is not None for card in cards.values()),
        "rule": sum(card["method"] == "rule" and card["failed_hash"] is None for card in cards.values()),
        "failed": sum(
            card["status"] == "failed" or card["failed_hash"] is not None for card in cards.values()
        ),
        "truncated": sum(card["truncated"] for card in cards.values()),
    }
    items = sum(len(card["items"]) for card in done.values())
    dropped = sum(card["dropped"] for card in done.values())
    detail_lengths = [len(card.get("detail", "")) for card in done.values()]
    detail_clipped = conn.execute(
        "SELECT COUNT(*) FROM ai_run WHERE stage='thread_card_detail'"
        " AND json_extract(params,'$.detail_clipped')=1"
    ).fetchone()[0]
    coverage = answer_coverage(questions, list(done.values()))
    without = answer_coverage(questions, list(done.values()), kinds=tuple(k for k in KINDS if k != "result"))
    seconds = {stage: {"seconds": 0.0, "calls": 0} for stage in STAGES}
    for stage, start, end in conn.execute("SELECT stage,started_at,finished_at FROM ai_run"):
        if stage in seconds:
            seconds[stage]["calls"] += 1
            seconds[stage]["seconds"] += max(
                0.0,
                (
                    datetime.fromisoformat(end.replace("Z", "+00:00"))
                    - datetime.fromisoformat(start.replace("Z", "+00:00"))
                ).total_seconds(),
            )
    result = {
        "cards": counts,
        "detail": {
            "empty": detail_lengths.count(0),
            "average_chars": _ratio(sum(detail_lengths), len(detail_lengths)),
            "clipped": detail_clipped,
            "failed": sum(
                card["method"] == "llm"
                and not card.get("detail")
                and card.get("detail_hash") == card["input_hash"]
                for card in done.values()
            ),
        },
        "format_fail_rate": _ratio(counts["failed"], counts["llm"]),
        "quote_pass_rate": _ratio(items, items + dropped),
        "state": state_confusion(
            gold.states, {key: done[tid]["state"] for key, tid in threads.items() if tid in done}
        ),
        "role_accuracy": _ratio(role_right, role_total),
        "excluded": excluded,
        "excluded_location": excluded_location,
        "card_answer_coverage": coverage | {"citable_without_results": without["citable"]},
        "seconds": seconds,
    }
    for kind, values in totals.items():
        precision, recall = precision_recall(tuple(values))
        result[kind] = {"precision": precision, "recall": recall}
        result[kind].update(
            {"state_agreement": _ratio(action_right, action_total)}
            if kind == "action"
            else {"adjusted": adjusted[kind]}
        )
    return result
