"""검색·관련도 채점·글자 비교·재검색을 고정 순서로 실행한다."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget, next_strategy
from mailmgr.features.qa.ports import Deps, EvidenceResult, RelatedThread
from mailmgr.features.qa.reader import DATA_BANNER, explore, register_images, row_header
from mailmgr.features.qa.versions import attachment_header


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


def _other_threads(
    threads: Sequence[RelatedThread], relevant: set[int], deps: Deps
) -> tuple[RelatedThread, ...]:
    if not threads:
        return ()
    visible = {row.mail_id: row for row in deps.read.rows([thread.last.mail_id for thread in threads])}
    remaining = []
    seen = set(relevant)
    for thread in threads:
        last = visible.get(thread.last.mail_id)
        if last is None or last.thread_id != thread.thread_id or thread.thread_id in seen:
            continue
        remaining.append(replace(thread, last=last))
        seen.add(thread.thread_id)
        if len(remaining) == 3:
            break
    return tuple(remaining)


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
) -> EvidenceResult:
    tried: list[str] = []
    notices: list[str] = []
    version_numbers: list[int] = []
    threads: tuple[RelatedThread, ...] = ()
    variants, people = tuple(variants[:3]), tuple(people[:5])

    def finish() -> EvidenceResult:
        return EvidenceResult(
            tuple(version_numbers), notices=tuple(notices), threads=_other_threads(threads, set(), deps)
        )

    while True:
        check_cancel()
        if budget.time_left() <= 0:
            return finish()
        conditions = dict(
            query=query,
            variants=variants,
            date_from=date_from,
            date_to=date_to,
            people=people,
            in_attachments=in_attachments,
        )
        ledger.record_search(conditions)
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
        threads = outcome.threads
        if outcome.keyword_only and "keyword_only" not in notices:
            notices.append("keyword_only")
        if budget.time_left() <= 0:
            return finish()
        # 각 후보의 원문 몫을 나눠 긴 메일 8개도 단계 문맥에 들어가게 한다.
        limit = deps.llm.input_chars("qa_evidence")
        query_text = query[: max(0, limit // 5)]
        candidates = list(outcome.candidates[:8])
        headers = [
            attachment_header(c, row_header(c.row), deps.read, ledger, version_numbers, tool="find_evidence")
            for c in candidates
        ]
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
                return finish()
            candidates = [replace(c, text=c.text[: len(c.text) // 2]) for c in candidates]
        try:
            result = deps.llm.call(
                "qa_evidence",
                [HumanMessage(message)],
                validate=_grade,
                time_left=budget.time_left(),
            )
            check_cancel()
            if result.status != "done":
                return finish()
            grade = _grade(result.text)
        except (ValueError, TypeError):
            return finish()
        numbers: list[int] = []
        mails: list[int] = []
        relevant_threads: set[int] = set()
        seen: set[int] = set()
        for item in grade["candidates"]:
            check_cancel()
            if not isinstance(item, dict):
                continue
            n = item.get("n")
            if type(n) is not int or not 1 <= n <= len(candidates) or n in seen:
                continue
            seen.add(n)
            if item.get("relevant") is not True or not isinstance(item.get("quotes"), list):
                continue
            candidate = candidates[n - 1]
            current = deps.read.rows([candidate.row.mail_id])
            if not current:
                continue
            for quote in item["quotes"][:3]:
                if not isinstance(quote, str):
                    continue
                number = ledger.add_passage(
                    candidate.row.mail_id,
                    candidate.text,
                    quote,
                    header=headers[n - 1],
                    owner_kind=candidate.owner_kind,
                    part=candidate.part,
                    attachment_id=candidate.attachment_id,
                    blob_hash=candidate.blob_hash,
                )
                if number is not None:
                    numbers.append(number)
                    mails.append(candidate.row.mail_id)
                    if current[0].thread_id is not None:
                        relevant_threads.add(current[0].thread_id)
        if numbers:
            images = register_images(deps, ledger, mails, check_cancel)
            return EvidenceResult(
                tuple([*version_numbers, *numbers]),
                images,
                tuple(notices),
                threads=_other_threads(threads, relevant_threads, deps),
            )
        new_query = grade.get("new_query")
        if not isinstance(new_query, str) or new_query.strip() == query.strip():
            new_query = None
        strategy = next_strategy(
            ledger.research_used, tried, new_query=new_query, has_filters=bool(date_from or date_to or people)
        )
        if strategy is None or budget.time_left() <= 0 or not ledger.use_research():
            return finish()
        tried.append(strategy)
        if strategy == "rewrite":
            query, variants = str(new_query).strip(), ()
        elif strategy == "relax":
            date_from, date_to, people = None, None, ()
        else:
            found = explore(query, deps=deps, ledger=ledger, budget=budget, check_cancel=check_cancel)
            return replace(
                found,
                evidence=tuple([*version_numbers, *found.evidence]),
                notices=tuple(dict.fromkeys((*notices, *found.notices))),
                threads=_other_threads(threads, set(), deps),
            )
