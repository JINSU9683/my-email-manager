"""검색·관련도 채점·글자 비교·재검색을 고정 순서로 실행한다."""

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget, next_strategy
from mailmgr.features.qa.ports import Candidate, Deps, EvidenceResult, QaLlm
from mailmgr.features.qa.reader import DATA_BANNER, explore, register_images, row_header
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.versions import attachment_header

MAX_QUOTES = 5  # 후보당 근거 문장 수(E1: 3 → 5)


def _grade(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict) or not isinstance(value.get("candidates"), list):
        raise ValueError("invalid_grade")
    for item in value["candidates"]:
        if (
            not isinstance(item, dict)
            or type(item.get("n")) is not int
            or type(item.get("relevant")) is not bool
            or not isinstance(item.get("quotes"), list)
            or not all(isinstance(q, str) for q in item["quotes"])
        ):
            raise ValueError("invalid_grade")
    if "new_query" in value and not isinstance(value["new_query"], str):
        raise ValueError("invalid_grade")
    return value


def _candidate_record(rank: int, candidate: Candidate) -> dict[str, Any]:
    return dict(
        rank=rank,
        mail_id=candidate.row.mail_id,
        owner_kind=candidate.owner_kind,
        part=candidate.part,
        attachment_id=candidate.attachment_id,
        blob_hash=candidate.blob_hash,
        text_chars=len(candidate.text),
        sent_chars=0,
        header=None,
        text="",
    )


def _registration(
    rank: int,
    mail_id: int,
    *,
    relevant: bool = True,
    quote: str | None = None,
    number: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "register": dict(
            n=rank, mail_id=mail_id, relevant=relevant, quote=quote, registered=number, reason=reason
        )
    }


def _grade_candidates(
    llm: QaLlm,
    message: str,
    budget: Budget,
    check_cancel: Callable[[], None],
    event: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str]:
    # 검증에서 예외를 낸 응답도 이력에 남긴다. 게이트웨이의 형식 재시도는 그대로 둔다.
    rejected_output: str | None = None

    def validate(text: str) -> dict[str, Any]:
        nonlocal rejected_output
        try:
            return _grade(text)
        except (ValueError, TypeError):
            rejected_output = text
            raise

    baseline = llm.usage() if event is not None else None
    grade = None
    status, output, error = "failed", "", None
    try:
        result = llm.call(
            "qa_evidence",
            [HumanMessage(message)],
            validate=validate if event is not None else _grade,
            time_left=budget.time_left(),
        )
        status, output = result.status, result.text
        check_cancel()
        if status == "done":
            grade = _grade(output)
        else:
            error = "invalid_grade" if output == rejected_output else "grader_failed"
    except (ValueError, TypeError):
        status = "failed"
        output = rejected_output if rejected_output is not None else output
        error = "invalid_grade"
    except Exception as exc:
        status, error = "failed", type(exc).__name__
        raise
    finally:
        if event is not None and baseline is not None:
            event.update(status=status, output=output, error=error, tokens=(llm.usage() - baseline).as_dict())
    return grade, error or ""


def _versions_event(ledger: Ledger, numbers: Sequence[int]) -> dict[str, Any]:
    return {
        "versions": [
            dict(
                number=entry.number,
                label=entry.label,
                conditions=entry.conditions,
                mail_ids=list(entry.mail_ids),
            )
            for entry in map(ledger.get, numbers)
        ]
    }


def _images_event(ledger: Ledger, numbers: Sequence[int]) -> dict[str, Any]:
    return {
        "images": [
            dict(
                number=image.number,
                mail_id=image.mail_id,
                blob_hash=image.blob_hash,
                description=image.description,
            )
            for image in map(ledger.image, numbers)
        ]
    }


def _register_chunks(
    candidates: Sequence[Candidate],
    deps: Deps,
    ledger: Ledger,
    check_cancel: Callable[[], None],
    notices: list[str],
    events: list[dict[str, Any]] | None,
    records: list[dict[str, Any]],
) -> EvidenceResult:
    versions: list[int] = []
    numbers: list[int] = []
    mails: list[int] = []
    for rank, candidate in enumerate(candidates, 1):
        check_cancel()
        mail_id = candidate.row.mail_id
        if not deps.read.rows([mail_id]):
            if events is not None:
                events.append(_registration(rank, mail_id, reason="mail_unavailable"))
            continue
        previous_versions = len(versions)
        header = attachment_header(
            candidate, row_header(candidate.row), deps.read, ledger, versions, tool="semantic_search"
        )
        number = ledger.add_chunk(
            mail_id,
            candidate.text,
            header=header,
            owner_kind=candidate.owner_kind,
            part=candidate.part,
            attachment_id=candidate.attachment_id,
            blob_hash=candidate.blob_hash,
        )
        numbers.append(number)
        mails.append(mail_id)
        if events is not None:
            records[rank - 1]["header"] = header
            if len(versions) > previous_versions:
                events.append(_versions_event(ledger, versions[previous_versions:]))
            events.append(_registration(rank, mail_id, number=number))
    images = register_images(deps, ledger, mails, check_cancel)
    if events is not None and images:
        events.append(_images_event(ledger, images))
    return EvidenceResult(tuple(dict.fromkeys([*versions, *numbers])), images, tuple(notices))


def _register_quotes(
    items: Sequence[dict[str, Any]],
    candidates: Sequence[Candidate],
    headers: Sequence[dict[str, object]],
    deps: Deps,
    ledger: Ledger,
    check_cancel: Callable[[], None],
    events: list[dict[str, Any]] | None,
) -> tuple[list[int], list[int]]:
    numbers: list[int] = []
    mails: list[int] = []
    seen: set[int] = set()
    for item in items:
        check_cancel()
        n = item["n"]
        if not 1 <= n <= len(candidates) or n in seen:
            continue
        seen.add(n)
        candidate = candidates[n - 1]
        mail_id = candidate.row.mail_id
        quotes = item["quotes"]
        if not item["relevant"]:
            if events is not None:
                events.extend(
                    _registration(n, mail_id, relevant=False, quote=q, reason="irrelevant")
                    for q in quotes or [None]
                )
            continue
        if not deps.read.rows([mail_id]):
            if events is not None:
                events.extend(
                    _registration(n, mail_id, quote=q, reason="mail_unavailable") for q in quotes or [None]
                )
            continue
        for quote in quotes[:MAX_QUOTES]:
            number = ledger.add_passage(
                mail_id,
                candidate.text,
                quote,
                header=headers[n - 1],
                owner_kind=candidate.owner_kind,
                part=candidate.part,
                attachment_id=candidate.attachment_id,
                blob_hash=candidate.blob_hash,
            )
            if events is not None:
                events.append(
                    _registration(
                        n,
                        mail_id,
                        quote=quote,
                        number=number,
                        reason="quote_mismatch" if number is None else None,
                    )
                )
            if number is not None:
                numbers.append(number)
                mails.append(mail_id)
        if events is not None:
            if not quotes:
                events.append(_registration(n, mail_id, reason="no_quote"))
            events.extend(_registration(n, mail_id, quote=q, reason="quote_limit") for q in quotes[3:])
    return numbers, mails


@contextmanager
def _preserve_failed_history(events: list[dict[str, Any]]) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        events.append(dict(end="failed", error=type(exc).__name__))
        exc.evidence_history = events  # type: ignore[attr-defined]
        raise


def find_evidence(
    query: str,
    *,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
    variants: Sequence[str] = (),
    date_from: str | None = None,
    date_to: str | None = None,
    people: Sequence[str] = (),
    in_attachments: bool = True,
    evidence_mode: EvidenceMode = "grader",
    history: bool = False,
    explore_fallback: bool = True,
) -> EvidenceResult:
    events: list[dict[str, Any]] | None = [] if history else None
    round_number = 0
    tried: list[str] = []
    notices: list[str] = []
    version_numbers: list[int] = []
    variants, people = tuple(variants[:3]), tuple(people[:5])

    def finish(end: str, result: EvidenceResult | None = None) -> EvidenceResult:
        if result is None:
            result = EvidenceResult(tuple(version_numbers), notices=tuple(notices))
        if events is None:
            return result
        events.append({"end": end})
        return replace(result, history=events)

    def fallback() -> EvidenceResult:
        if not explore_fallback:
            if events is not None:
                events.append({"would_explore": True})
            return finish("would_explore")
        found = explore(
            query, deps=deps, ledger=ledger, budget=budget, check_cancel=check_cancel, history=history
        )
        if events is not None:
            events.append({"explore": found.history or []})
        return finish(
            "explore",
            replace(
                found,
                evidence=tuple([*version_numbers, *found.evidence]),
                notices=tuple(dict.fromkeys((*notices, *found.notices))),
            ),
        )

    with _preserve_failed_history(events) if events is not None else nullcontext():
        while True:
            check_cancel()
            if budget.time_left() <= 0:
                return finish("time")
            conditions = dict(
                query=query,
                variants=variants,
                date_from=date_from,
                date_to=date_to,
                people=people,
                in_attachments=in_attachments,
            )
            ledger.record_search(conditions)
            search_event = None
            records: list[dict[str, Any]] = []
            if events is not None:
                round_number += 1
                search_event = dict(
                    search=round_number, conditions=conditions, keyword_only=None, candidates=records
                )
                events.append(search_event)
            outcome = deps.search.search(
                query,
                variants=variants,
                date_from=date_from,
                date_to=date_to,
                people=people,
                in_attachments=in_attachments,
                limit=8,
                ready_wait=min(15.0, budget.time_left()),
                check_cancel=check_cancel,
            )
            check_cancel()
            if search_event is not None:
                search_event["keyword_only"] = outcome.keyword_only
                records.extend(_candidate_record(rank, c) for rank, c in enumerate(outcome.candidates[:8], 1))
            if outcome.keyword_only and "keyword_only" not in notices:
                notices.append("keyword_only")
            if budget.time_left() <= 0:
                return finish("time")
            if evidence_mode == "direct":
                if outcome.candidates:
                    result = _register_chunks(
                        outcome.candidates[:8], deps, ledger, check_cancel, notices, events, records
                    )
                    return finish("found" if result.evidence else "no_evidence", result)
                if tried or not ledger.use_research():
                    return finish("research_limit")
                if date_from or date_to or people:
                    if events is not None:
                        events.append(dict(strategy="relax", new_query=None))
                    tried.append("relax")
                    date_from, date_to, people = None, None, ()
                    continue
                if events is not None:
                    events.append(dict(strategy="explore", new_query=None))
                return fallback()
            # 각 후보의 원문 몫을 나눠 긴 메일 8개도 단계 문맥에 들어가게 한다.
            limit = deps.llm.input_chars("qa_evidence")
            query_text = query[: max(0, limit // 5)]
            candidates = list(outcome.candidates[:8])
            previous_versions = len(version_numbers)
            headers = [
                attachment_header(
                    c, row_header(c.row), deps.read, ledger, version_numbers, tool="semantic_search"
                )
                for c in candidates
            ]
            if events is not None:
                for record, header in zip(records, headers, strict=True):
                    record["header"] = header
                if len(version_numbers) > previous_versions:
                    events.append(_versions_event(ledger, version_numbers[previous_versions:]))
            overhead = len(json.dumps(headers, ensure_ascii=False)) + len(query_text) + 1000
            share = max(0, (limit - overhead) // max(1, len(candidates)))
            candidates = [replace(c, text=c.text[:share]) for c in candidates]
            while True:
                payload = {
                    "question": query_text,
                    "candidates": [
                        dict(n=n, header=headers[n - 1], text=c.text) for n, c in enumerate(candidates, 1)
                    ],
                }
                message = DATA_BANNER + "\n" + json.dumps(payload, ensure_ascii=False)
                if len(message) + 700 <= limit:
                    break
                if not any(c.text for c in candidates):
                    return finish("too_long")
                candidates = [replace(c, text=c.text[: len(c.text) // 2]) for c in candidates]
            grade_event = None
            if events is not None:
                for record, candidate in zip(records, candidates, strict=True):
                    record.update(sent_chars=len(candidate.text), text=candidate.text)
                grade_event = dict(grade=round_number, input=message, input_chars=len(message))
                events.append(grade_event)
            grade, error = _grade_candidates(deps.llm, message, budget, check_cancel, grade_event)
            if grade is None:
                return finish(error)
            if grade_event is not None:
                grade_event.update(
                    candidates=[
                        dict(n=item["n"], relevant=item["relevant"], quote_count=len(item["quotes"]))
                        for item in grade["candidates"]
                    ],
                    new_query=grade.get("new_query"),
                )
            numbers, mails = _register_quotes(
                grade["candidates"], candidates, headers, deps, ledger, check_cancel, events
            )
            if numbers:
                images = register_images(deps, ledger, mails, check_cancel)
                if events is not None and images:
                    events.append(_images_event(ledger, images))
                return finish(
                    "found", EvidenceResult(tuple([*version_numbers, *numbers]), images, tuple(notices))
                )
            new_query = grade.get("new_query")
            if not isinstance(new_query, str) or new_query.strip() == query.strip():
                new_query = None
            strategy = next_strategy(
                ledger.research_used,
                tried,
                new_query=new_query,
                has_filters=bool(date_from or date_to or people),
            )
            if strategy is None:
                return finish("research_limit")
            if budget.time_left() <= 0:
                return finish("time")
            if not ledger.use_research():
                return finish("research_limit")
            if events is not None:
                events.append(
                    dict(
                        strategy="explore" if strategy == "okf" else strategy,
                        new_query=grade.get("new_query"),
                    )
                )
            tried.append(strategy)
            if strategy == "rewrite":
                query, variants = str(new_query).strip(), ()
            elif strategy == "relax":
                date_from, date_to, people = None, None, ()
            else:
                return fallback()
