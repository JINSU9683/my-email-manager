"""적재 정답 v3 `parser_cases`: 인용 경계·깊이·머리 항목을 사례별로 맞춘다(결정적, LLM 없음).

저장된 정규화 결과만 본다. 인용 머리는 저장된 원문을 지금 머리 해석기로 다시 읽는다.
규칙은 docs/design-docs/ingest-benchmark-design.md "구현 결정"에 둔다. 보고서에는 사례 번호와
처음 틀린 검사 이름만 남긴다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from mailmgr.features.ingestion.domain.gold_eval import AppMail, Item, message_key, visible
from mailmgr.features.ingestion.domain.people import Person
from mailmgr.features.ingestion.domain.quotes import QuoteHeader, parse_header


def _wall(value: str | None) -> str | None:
    """정답 시각을 머리에 적힌 현지 시각(분 단위, 시간대 없음)으로."""
    if not value:
        return None
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        .replace(tzinfo=None)
        .isoformat(timespec="minutes")
    )


def _names(people: Iterable[Person]) -> list[str]:
    return sorted(visible(p.name or p.address) for p in people)


def _gold_names(values: Iterable[Mapping[str, Any]]) -> list[str]:
    return sorted(visible(v.get("name") or v.get("address")) for v in values)


def _expected_header(case: Mapping[str, Any], originals: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    if case.get("expected_header") is not None:
        return dict(case["expected_header"])
    source = originals.get(case.get("source") or "")
    if source is None:
        return {}
    return {  # v1.3.0 사례: 원래 메일의 보낸 사람·시각·제목
        "sender": {"status": "present", "value": [source["from"]]},
        "sent": {"status": "present", "value": source.get("sent_at")},
        "subject": {"status": "present", "value": source.get("subject")},
    }


def _sender_ok(header: QuoteHeader, spec: Mapping[str, Any]) -> bool:
    if spec["status"] != "present":
        return not (header.sender_name or header.sender_address)
    want = spec["value"][0]
    address = (want.get("address") or "").lower()
    if address and address != (header.sender_address or "").lower():
        return False
    if not want.get("name") or visible(want["name"]) == visible(header.sender_name):
        return True
    return bool(address and header.sender_name)  # 주소가 같으면 표시 이름이 달라도 맞다.


def _header_checks(header: QuoteHeader, expected: Mapping[str, Any]) -> list[tuple[str, bool]]:
    checks: list[tuple[str, bool]] = []
    for name, spec in expected.items():
        present = spec["status"] == "present"
        if name == "sender":
            ok = _sender_ok(header, spec)
        elif name == "sent":
            got = header.sent_local.isoformat(timespec="minutes") if header.sent_local else None
            ok = got == _wall(spec["value"]) if present else got is None and header.sent_absent
        elif name == "subject":
            ok = visible(header.subject) == visible(spec["value"]) if present else not header.subject
        elif name in ("to", "cc"):
            people = _names(header.to if name == "to" else header.cc)
            ok = people == _gold_names(spec["value"]) if present else not people
        else:
            continue
        checks.append((f"header_{name}", ok))
    return checks


def _case_checks(
    case: Mapping[str, Any], mail: AppMail, originals: Mapping[str, Mapping[str, Any]]
) -> list[tuple[str, bool]]:
    no_boundary = case.get("expected_boundary") is False or case.get("depth") is None
    expected_quotes = 0 if no_boundary else int(case["depth"])
    checks = [("quote_count", len(mail.quotes) == expected_quotes)]
    new_text = visible(mail.new_body_md)
    needles = case.get("previous_body_contains") or (
        [case["body_contains"]] if case.get("body_contains") else []
    )
    if needles:
        checks.append(("new_body", all(visible(n) in new_text for n in needles)))
    quote_needle = case.get("quote_body_contains") or case.get("quote_contains")
    if quote_needle and expected_quotes:
        checks.append(
            ("quote_body", bool(mail.quotes) and visible(quote_needle) in visible(mail.quotes[0].text_md))
        )
    if not expected_quotes or not mail.quotes:
        return checks
    raw = mail.quotes[0].header_raw
    header = parse_header(raw) if raw else QuoteHeader(raw="")
    checks += _header_checks(header, _expected_header(case, originals))
    if case.get("on_behalf_of"):
        rep = header.sender_representing
        checks.append(
            ("on_behalf_of", visible(case["on_behalf_of"]["name"]) in visible(rep.name if rep else ""))
        )
        checks.append(
            ("sender_display", visible(case["sender_display"]["name"]) == visible(header.sender_name))
        )
    return checks


def score_parser_cases(gold: Mapping[str, Any], mails: Sequence[AppMail]) -> Item:
    """사례마다 모든 검사가 맞아야 맞음. 틀린 모양은 처음 틀린 검사 이름(메일이 없으면 `mail_missing`)."""
    originals = {o["oid"]: o for o in gold.get("originals", [])}
    by_key = {message_key(m.message_id): m for m in mails if not m.is_restored and m.message_id}
    item = Item()
    for case in gold.get("parser_cases", []):
        structure = str(case.get("structure") or "v1.3.0")
        mail = by_key.get(message_key(case.get("message_id")))
        if mail is None:
            item.add(False, oid=case["id"], mail_id=None, kind="mail_missing", structure=structure)
            continue
        failed = [name for name, ok in _case_checks(case, mail, originals) if not ok]
        item.add(
            not failed, oid=case["id"], mail_id=mail.id, kind=failed[0] if failed else "", structure=structure
        )
    return item
