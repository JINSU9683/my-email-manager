"""검색·관련도 채점·글자 비교·재검색을 고정 순서로 실행한다."""

import json
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget, next_strategy
from mailmgr.features.qa.ports import Candidate, Deps, EvidenceResult, Passage, QaLlm
from mailmgr.features.qa.reader import DATA_BANNER, explore, register_images, row_header
from mailmgr.features.qa.report import register_passage, source_prefix
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.versions import attachment_header, attachment_preview, file_header

MAX_QUOTES = 5
MAX_CHUNKS = 3
_GRADER_MARGIN = 700


def _grade(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict) or not isinstance(value.get("quotes"), list):
        raise ValueError("invalid_grade")
    for item in value["quotes"]:
        if (
            not isinstance(item, dict)
            or type(item.get("source")) is not int
            or not isinstance(item.get("quote"), str)
        ):
            raise ValueError("invalid_grade")
    if any(key in value and not isinstance(value[key], str) for key in ("note", "new_query")):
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


def _grader_input(
    query: str,
    candidates: Sequence[Candidate],
    deps: Deps,
    records: list[dict[str, Any]],
    check_cancel: Callable[[], None],
) -> tuple[str, dict[int, tuple[int, Passage]]] | None:
    limit = deps.llm.input_chars("qa_evidence", body_only=True)
    query_text = query[: max(0, limit // 5)]
    payload: dict[str, Any] = {"question": query_text, "candidates": []}
    sources: dict[int, tuple[int, Passage]] = {}
    displayed: list[tuple[list[str], int]] = []
    for rank, candidate in enumerate(candidates, 1):
        header = row_header(candidate.row)
        prefixes: list[str] = []
        payload["candidates"].append(dict(n=rank, header=header, sources=prefixes))
        for position, chunk in enumerate((candidate, *candidate.other_chunks[: MAX_CHUNKS - 1])):
            check_cancel()
            number = len(sources) + 1
            sources[number] = rank, chunk
            if chunk.owner_kind == "attachment":
                name = attachment_preview(chunk, deps.read)
            elif chunk.owner_kind == "image":
                name = str(file_header(chunk.file_name or "이름 없는 이미지", None)["file"])
            else:
                name = ""
            location = f"메일 {candidate.row.mail_id}" + (f" · {name}" if name else "")
            prefixes.append(source_prefix(number, chunk.part, f"{location}: "))
            displayed.append((prefixes, position))
    frame = DATA_BANNER + "\n"
    remaining = limit - _GRADER_MARGIN - len(frame) - len(json.dumps(payload, ensure_ascii=False))
    if remaining < 0:
        return None
    share = remaining // max(1, len(sources))
    for number, (prefixes, position) in enumerate(displayed, 1):
        rank, chunk = sources[number]
        # JSON의 따옴표·역슬래시·제어 문자 이스케이프까지 각 조각 몫에 넣는다.
        size = (
            bisect_right(
                range(min(share, len(chunk.text)) + 1),
                share,
                key=lambda end: len(json.dumps(chunk.text[:end], ensure_ascii=False)) - 2,
            )
            - 1
        )
        visible = chunk.text[:size]
        prefixes[position] += visible
        sources[number] = rank, replace(chunk, text=visible)
        if records:
            records[rank - 1]["chunks"].append(
                dict(
                    source=number,
                    owner_kind=chunk.owner_kind,
                    part=chunk.part,
                    attachment_id=chunk.attachment_id,
                    blob_hash=chunk.blob_hash,
                    location=asdict(chunk.location) if chunk.location else None,
                    selected_by=(
                        "match"
                        if position == 0
                        else "distance"
                        if chunk.distance_rank is not None
                        else "source_order"
                    ),
                    distance_rank=chunk.distance_rank,
                    text_chars=len(chunk.text),
                    sent_chars=len(visible),
                    text=visible,
                )
            )
    return frame + json.dumps(payload, ensure_ascii=False), sources


def _source_headers(
    sources: dict[int, tuple[int, Passage]],
    quoted_sources: set[int],
    deps: Deps,
    ledger: Ledger,
    version_numbers: list[int],
    check_cancel: Callable[[], None],
) -> dict[int, dict[str, object]]:
    headers = {}
    for source, (_, chunk) in sources.items():
        check_cancel()
        if source not in quoted_sources or not chunk.text.strip():
            continue
        header = row_header(chunk.row)
        if chunk.owner_kind == "image":
            header.update(file_header(chunk.file_name or "이름 없는 이미지", None))
        headers[source] = attachment_header(
            chunk, header, deps.read, ledger, version_numbers, tool="semantic_search"
        )
    return headers


def _register_quotes(
    items: Sequence[dict[str, Any]],
    sources: dict[int, tuple[int, Passage]],
    headers: dict[int, dict[str, object]],
    deps: Deps,
    ledger: Ledger,
    check_cancel: Callable[[], None],
    events: list[dict[str, Any]] | None,
) -> tuple[list[int], list[int]]:
    numbers: list[int] = []
    mails: list[int] = []
    counts: Counter[int] = Counter()
    for item in items:
        check_cancel()
        source, quote = item["source"], item["quote"]
        counts[source] += 1
        match = sources.get(source)
        rank, mail_id, number = None, None, None
        reason: str | None
        if match is None:
            reason = "unknown_source"
        else:
            rank, chunk = match
            mail_id = chunk.row.mail_id
            if counts[source] > MAX_QUOTES:
                reason = "quote_limit"
            elif source not in headers:
                reason = "empty_source"
            elif not deps.read.rows([mail_id]):
                reason = "mail_unavailable"
            else:
                number = register_passage(ledger, chunk, quote, headers[source])
                reason = "quote_mismatch" if number is None else None
        if events is not None:
            events.append(
                {
                    "register": dict(
                        source=source, n=rank, mail_id=mail_id, quote=quote, registered=number, reason=reason
                    )
                }
            )
        if number is not None and mail_id is not None:
            numbers.append(number)
            mails.append(mail_id)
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
                evidence_chunks=1 if evidence_mode == "direct" else MAX_CHUNKS,
                ready_wait=min(15.0, budget.time_left()),
                check_cancel=check_cancel,
            )
            check_cancel()
            if search_event is not None:
                search_event["keyword_only"] = outcome.keyword_only
                for rank, candidate in enumerate(outcome.candidates[:8], 1):
                    records.append(
                        _candidate_record(rank, candidate)
                        if evidence_mode == "direct"
                        else dict(rank=rank, mail_id=candidate.row.mail_id, chunks=[])
                    )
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
            grader_input = _grader_input(query, outcome.candidates[:8], deps, records, check_cancel)
            if grader_input is None:
                return finish("too_long")
            message, sources = grader_input
            grade_event = None
            if events is not None:
                grade_event = dict(grade=round_number, input=message, input_chars=len(message))
                events.append(grade_event)
            grade, error = _grade_candidates(deps.llm, message, budget, check_cancel, grade_event)
            if grade is None:
                return finish(error, EvidenceResult(notices=tuple(notices)))
            if grade_event is not None:
                grade_event.update(note=grade.get("note", ""), new_query=grade.get("new_query"))
            previous_versions = len(version_numbers)
            quoted_sources = {item["source"] for item in grade["quotes"]}
            headers = _source_headers(sources, quoted_sources, deps, ledger, version_numbers, check_cancel)
            if events is not None and len(version_numbers) > previous_versions:
                events.append(_versions_event(ledger, version_numbers[previous_versions:]))
            numbers, mails = _register_quotes(
                grade["quotes"], sources, headers, deps, ledger, check_cancel, events
            )
            if numbers:
                images = register_images(deps, ledger, mails, check_cancel)
                if events is not None and images:
                    events.append(_images_event(ledger, images))
                return finish(
                    "found", EvidenceResult(tuple([*version_numbers, *numbers]), images, tuple(notices))
                )
            new_query = grade.get("new_query")
            if isinstance(new_query, str):
                new_query = new_query.strip()
            if not new_query or new_query == query.strip():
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
