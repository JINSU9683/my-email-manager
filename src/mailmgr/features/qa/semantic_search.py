"""검색·관련도 채점·글자 비교·재검색을 고정 순서로 실행한다."""

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget, next_strategy
from mailmgr.features.qa.events import activity_step, trace_note
from mailmgr.features.qa.explore import DATA_BANNER, explore, register_images
from mailmgr.features.qa.ports import (
    DEFAULT_RATIO,
    Candidate,
    Deps,
    EvidenceResult,
    MailQuery,
    Passage,
    QaLlm,
    SearchOutcome,
)
from mailmgr.features.qa.report import (
    QuoteRegistration,
    ReportQuotes,
    mail_source_heading,
    report_feedback,
    row_header,
    source_prefix,
)
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.versions import attachment_header, file_header

MAX_QUOTES = 5
# 한 번의 채점 응답에서 받는 인용 수. 비슷한 메일이 많을 때 인용이 끝없이 늘어 출력 한도를 넘는 것을 막는다.
MAX_RESPONSE_QUOTES = 40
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
    messages: Sequence[BaseMessage],
    budget: Budget,
    check_cancel: Callable[[], None],
    event: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str, str]:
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
            "qa_semantic_search",
            messages,
            validate=validate if event is not None else _grade,
            time_left=budget.time_left(),
        )
        status, output = result.status, result.text
        check_cancel()
        if status == "done":
            grade = _grade(output)
        else:
            error = (
                "invalid_grade"
                if output == rejected_output
                else "output_limit"
                if result.cut
                else "grader_failed"
            )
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
    return grade, error or "", output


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


# 원천 줄 안에서만 줄바꿈을 공백으로 표시한다. 대조용 원문은 표 행 구분을 보존한다.
_ONE_LINE = str.maketrans(dict.fromkeys("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029", " "))


@dataclass(frozen=True)
class _GraderSource:
    rank: int
    chunk: Passage
    position: int
    heading: tuple[str, str, str]
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class _GraderInput:
    question: str
    sources: Sequence[_GraderSource]

    def fit(
        self, limit: int, check_cancel: Callable[[], None], records: list[dict[str, Any]] | None = None
    ) -> tuple[str, dict[int, tuple[int, Passage]]] | None:
        frame = f"{DATA_BANNER}\n질문: {self.question.translate(_ONE_LINE)}"
        prefixes = [
            source_prefix(number, item.chunk.part, item.heading[0])
            for number, item in enumerate(self.sources, 1)
        ]
        remaining = limit - len(frame) - sum(len(prefix) + 3 for prefix in prefixes)  # 줄바꿈과 ': '
        if remaining < 0:
            return None
        count = max(1, len(self.sources))
        # 긴 제목과 발신자가 조각 글의 몫을 모두 차지하지 않게 한다.
        field_share = max(0, remaining // (count * 4) - 1)
        fields = [
            f"·{sender[:field_share]}·{subject[:field_share]}"
            for _, sender, subject in (item.heading for item in self.sources)
        ]
        remaining -= sum(map(len, fields))
        if remaining < 0:
            return None
        extra_share = remaining // (count * 2)
        extras = [_fit_details(item.details, extra_share) for item in self.sources]
        share = (remaining - sum(map(len, extras))) // count
        lines = [frame]
        sources: dict[int, tuple[int, Passage]] = {}
        for number, (prefix, item, field, extra) in enumerate(
            zip(prefixes, self.sources, fields, extras, strict=True), 1
        ):
            check_cancel()
            chunk = item.chunk
            visible = chunk.text[:share]
            displayed = visible.translate(_ONE_LINE)
            heading = item.heading[0] + field + extra
            lines.append(f"{prefix}{field}{extra}: {displayed}")
            sources[number] = item.rank, replace(chunk, text=f"{heading}: \n{visible}")
            if records:
                _record_source(records[item.rank - 1], number, chunk, displayed, heading, item.position)
        return "\n".join(lines), sources


def _fit_details(details: tuple[str, ...], share: int) -> str:
    size = share // max(1, len(details)) - 1  # 앞의 구분 점
    return "".join(f"·{field[:size]}" for field in details if size > field.index(":") + 2)


def _grader_input(
    query: str,
    candidates: Sequence[Candidate],
    deps: Deps,
    limit: int,
    check_cancel: Callable[[], None],
) -> _GraderInput:
    sources: list[_GraderSource] = []
    seen: set[int] = set()
    for rank, candidate in enumerate(candidates, 1):
        check_cancel()
        mail_id = candidate.row.mail_id
        mail = deps.read.mail_text(mail_id) if mail_id not in seen else None
        heading, details = mail_source_heading(candidate.row, mail)
        seen.add(mail_id)
        for position, chunk in enumerate((candidate, *candidate.other_chunks[: MAX_CHUNKS - 1])):
            check_cancel()
            sources.append(_GraderSource(rank, chunk, position, heading, details if position == 0 else ()))
    return _GraderInput(query[: max(0, limit // 5)], sources)


def _record_source(
    record: dict[str, Any], number: int, chunk: Passage, visible: str, heading: str, position: int
) -> None:
    selected_by = "distance" if chunk.distance_rank is not None else "source_order"
    if position == 0:
        selected_by = "match"
    record["chunks"].append(
        dict(
            source=number,
            owner_kind=chunk.owner_kind,
            part=chunk.part,
            attachment_id=chunk.attachment_id,
            blob_hash=chunk.blob_hash,
            location=asdict(chunk.location) if chunk.location else None,
            selected_by=selected_by,
            distance_rank=chunk.distance_rank,
            text_chars=len(chunk.text),
            sent_chars=len(visible),
            header=heading,
            text=visible,
        )
    )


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
    report: ReportQuotes,
    events: list[dict[str, Any]] | None,
    *,
    retry: bool,
) -> tuple[list[QuoteRegistration], list[int], list[int]]:
    entries: list[QuoteRegistration] = []
    numbers: list[int] = []
    mails: list[int] = []
    for entry in report.register(items, headers, retry=retry, source_limit=MAX_QUOTES):
        entries.append(entry)
        match = sources.get(entry.source)
        rank, mail_id = (match[0], match[1].row.mail_id) if match else (None, None)
        if events is not None:
            event: dict[str, Any] = {
                "register": dict(
                    source=entry.source,
                    n=rank,
                    mail_id=mail_id,
                    quote=entry.quote,
                    registered=entry.registered,
                    reason=entry.reason,
                )
            }
            if retry:
                event.update(retry=True)
            if entry.duplicate:
                event["register"]["duplicate"] = True
            events.append(event)
        if entry.registered is not None and not entry.duplicate and mail_id is not None:
            numbers.append(entry.registered)
            mails.append(mail_id)
    return entries, numbers, mails


def _grade_round(
    query: str,
    candidates: Sequence[Candidate],
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
    version_numbers: list[int],
    records: list[dict[str, Any]],
    events: list[dict[str, Any]] | None,
    round_number: int,
) -> tuple[dict[str, Any] | None, str, list[int], list[int]]:
    limit = deps.llm.input_chars("qa_semantic_search", body_only=True, ratio=DEFAULT_RATIO)
    grader_input = _grader_input(query, candidates, deps, limit, check_cancel)
    fitted = grader_input.fit(limit - _GRADER_MARGIN, check_cancel, records)
    if fitted is None:
        return None, "too_long", [], []
    message, sources = fitted

    report = ReportQuotes(
        {number: source for number, (_, source) in sources.items()}, deps.read, ledger, check_cancel
    )
    headers: dict[int, dict[str, object]] = {}

    def register(
        grade: dict[str, Any], *, retry: bool
    ) -> tuple[list[QuoteRegistration], list[int], list[int]]:
        previous_versions = len(version_numbers)
        quotes = grade["quotes"]
        if len(quotes) > MAX_RESPONSE_QUOTES:
            if events is not None:
                events.append(dict(quotes_over_limit=len(quotes) - MAX_RESPONSE_QUOTES, round=round_number))
            quotes = quotes[:MAX_RESPONSE_QUOTES]
        quoted = {item["source"] for item in quotes}
        headers.update(
            _source_headers(sources, quoted - headers.keys(), deps, ledger, version_numbers, check_cancel)
        )
        if events is not None and len(version_numbers) > previous_versions:
            events.append(_versions_event(ledger, version_numbers[previous_versions:]))
        return _register_quotes(quotes, sources, headers, report, events, retry=retry)

    def call(
        messages: Sequence[BaseMessage], event: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str, str]:
        if events is not None:
            events.append(event)
        with activity_step(
            deps.activity, "grade_evidence", trace=deps.trace, agent="semantic_search"
        ) as activity:
            grade, error, output = _grade_candidates(
                deps.llm, messages, budget, check_cancel, event if events is not None else None
            )
            if deps.trace is not None:
                activity["trace_output"] = dict(grade=grade, error=error or None)
            if grade is None:
                activity["status"] = "failed"
            elif deps.observe_activity_mails is not None and (grade.get("note") or grade.get("new_query")):
                deps.observe_activity_mails(source.row.mail_id for _, source in sources.values())
        if grade is not None and events is not None:
            event.update(note=grade.get("note", ""), new_query=grade.get("new_query"))
        return grade, error, output

    first = HumanMessage(message)
    grade, error, output = call([first], dict(grade=round_number, input=message, input_chars=len(message)))
    if grade is None:
        return None, error, [], []
    entries, numbers, mails = register(grade, retry=False)
    feedback = report_feedback(entries, "거부된 인용을 고쳐 같은 JSON 형식으로 한 번 더 내세요.")
    if feedback is None:
        return grade, "", numbers, mails

    feedback_text = json.dumps(feedback, ensure_ascii=False)
    # AIMessage에는 빈 도구 목록을 포함해 문맥 크기를 센다.
    retry_limit = deps.llm.input_chars("qa_semantic_search", body_only=True, ratio=DEFAULT_RATIO)
    retry_room = retry_limit - len(output) - len(feedback_text) - 2
    retry_input = message
    if len(message) > retry_room:
        refitted = grader_input.fit(retry_room, check_cancel)
        retry_input = refitted[0] if refitted is not None else ""
    skipped = "time" if budget.time_left() <= 0 else "too_long" if not retry_input else ""
    if skipped:
        if events is not None:
            events.append(dict(report_retry_skipped=skipped, round=round_number, feedback=feedback))
        return grade, "", numbers, mails
    retry, _, _ = call(
        [HumanMessage(retry_input), AIMessage(output), HumanMessage(feedback_text)],
        dict(
            report_retry=True,
            round=round_number,
            feedback=feedback,
            input=retry_input,
            input_chars=len(retry_input) + len(output) + len(feedback_text),
        ),
    )
    if retry is not None:
        _, extra_numbers, extra_mails = register(retry, retry=True)
        numbers.extend(extra_numbers)
        mails.extend(extra_mails)
        for key in ("note", "new_query"):
            if retry.get(key, "").strip():
                grade[key] = retry[key]
    return grade, "", numbers, mails


@contextmanager
def _preserve_failed_history(events: list[dict[str, Any]]) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        events.append(dict(end="failed", error=type(exc).__name__))
        exc.semantic_search_history = events  # type: ignore[attr-defined]
        raise


def semantic_search(
    query: str,
    *,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
    date_from: str | None = None,
    date_to: str | None = None,
    sender: str | None = None,
    recipient: str | None = None,
    to: str | None = None,
    in_attachments: bool = False,
    evidence_mode: EvidenceMode = "grader",
    history: bool = False,
    explore_fallback: bool = True,
) -> EvidenceResult:
    events: list[dict[str, Any]] | None = [] if history else None
    round_number = 0
    tried: list[str] = []
    notices: list[str] = []
    version_numbers: list[int] = []
    note = ""

    def relax() -> None:
        nonlocal date_from, date_to, sender, recipient, to, in_attachments
        date_from = date_to = sender = recipient = to = None
        in_attachments = True

    def finish(end: str, result: EvidenceResult | None = None) -> EvidenceResult:
        if result is None:
            result = EvidenceResult(tuple(version_numbers), notices=tuple(notices))
        if note and not result.note.strip():
            result = replace(result, note=note)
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
                date_from=date_from,
                date_to=date_to,
                sender=sender,
                recipient=recipient,
                to=to,
                in_attachments=in_attachments,
            )
            has_people = bool(sender or recipient or to)
            can_relax = bool(date_from or date_to or has_people or not in_attachments)
            ledger.record_search(conditions)
            search_event = None
            records: list[dict[str, Any]] = []
            if events is not None:
                round_number += 1
                search_event = dict(
                    search=round_number, conditions=conditions, keyword_only=None, candidates=records
                )
                events.append(search_event)
            with activity_step(
                deps.activity, "search_evidence", conditions, trace=deps.trace, agent="semantic_search"
            ) as activity:
                mail_ids = (
                    deps.read.mail_ids_matching(MailQuery(sender=sender, recipient=recipient, to=to))
                    if has_people
                    else None
                )
                no_matching_mails = mail_ids is not None and not mail_ids
                if no_matching_mails:
                    outcome = SearchOutcome((), False)
                else:
                    outcome = deps.search.search(
                        query,
                        date_from=date_from,
                        date_to=date_to,
                        mail_ids=mail_ids,
                        in_attachments=in_attachments,
                        limit=8,
                        evidence_chunks=1 if evidence_mode == "direct" else MAX_CHUNKS,
                        ready_wait=min(15.0, budget.time_left()),
                        check_cancel=check_cancel,
                    )
                check_cancel()
                activity["count"] = len(outcome.candidates)
                if deps.trace is not None:
                    activity["trace_output"] = dict(
                        keyword_only=outcome.keyword_only,
                        candidates=[c.row.mail_id for c in outcome.candidates],
                        people_filter=None if mail_ids is None else len(mail_ids),
                    )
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
                if tried:
                    return finish("research_limit")
                ledger.use_research()
                if can_relax:
                    if events is not None:
                        events.append(dict(strategy="relax", new_query=None))
                    tried.append("relax")
                    relax()
                    continue
                if events is not None:
                    events.append(dict(strategy="explore", new_query=None))
                return fallback()
            suggested_query = None
            if not no_matching_mails:
                grade, error, numbers, mails = _grade_round(
                    query,
                    outcome.candidates[:8],
                    deps,
                    ledger,
                    budget,
                    check_cancel,
                    version_numbers,
                    records,
                    events,
                    round_number,
                )
                if grade is None:
                    # 채점 실패는 근거 없음이 아니다(규칙 14). 메인이 실패로 알 수 있게 표시한다.
                    failed = "grade_too_long" if error == "too_long" else "grade"
                    kept = tuple(version_numbers) if error == "too_long" else ()
                    return finish(error, EvidenceResult(kept, notices=tuple(notices), failed=failed))
                if grade.get("note", "").strip():
                    note = grade["note"][:300]
                if numbers:
                    images = register_images(deps, ledger, mails, check_cancel)
                    if events is not None and images:
                        events.append(_images_event(ledger, images))
                    return finish(
                        "found", EvidenceResult(tuple([*version_numbers, *numbers]), images, tuple(notices))
                    )
                suggested_query = grade.get("new_query")
            new_query = (suggested_query or "").strip()
            if not new_query or new_query == query.strip():
                new_query = None
            strategy = next_strategy(tried, new_query=new_query, can_relax=can_relax)
            if strategy is None:
                return finish("research_limit")
            if budget.time_left() <= 0:
                return finish("time")
            ledger.use_research()
            trace_note(deps.trace, "semantic_search", "research", strategy=strategy, new_query=new_query)
            if events is not None:
                events.append(
                    dict(
                        strategy="explore" if strategy == "okf" else strategy,
                        new_query=suggested_query,
                    )
                )
            tried.append(strategy)
            if strategy == "rewrite":
                query = str(new_query)
            elif strategy == "relax":
                relax()
            else:
                return fallback()
