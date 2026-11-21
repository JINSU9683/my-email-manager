"""검색·관련도 채점·글자 비교·재검색을 고정 순서로 실행한다."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget, next_strategy
from mailmgr.features.qa.ports import Candidate, Deps, EvidenceResult
from mailmgr.features.qa.reader import DATA_BANNER, explore, register_images, row_header
from mailmgr.features.qa.settings import EvidenceMode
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


def _register_chunks(
    candidates: Sequence[Candidate],
    deps: Deps,
    ledger: Ledger,
    check_cancel: Callable[[], None],
    notices: list[str],
) -> EvidenceResult:
    versions: list[int] = []
    numbers: list[int] = []
    mails: list[int] = []
    for candidate in candidates:
        check_cancel()
        mail_id = candidate.row.mail_id
        if not deps.read.rows([mail_id]):
            continue
        header = attachment_header(
            candidate, row_header(candidate.row), deps.read, ledger, versions, tool="find_evidence"
        )
        numbers.append(
            ledger.add_chunk(
                mail_id,
                candidate.text,
                header=header,
                owner_kind=candidate.owner_kind,
                part=candidate.part,
                attachment_id=candidate.attachment_id,
                blob_hash=candidate.blob_hash,
            )
        )
        mails.append(mail_id)
    return EvidenceResult(
        tuple(dict.fromkeys([*versions, *numbers])),
        register_images(deps, ledger, mails, check_cancel),
        tuple(notices),
    )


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
    user_question: str = "",
) -> EvidenceResult:
    tried: list[str] = []
    notices: list[str] = []
    version_numbers: list[int] = []
    variants, people = tuple(variants[:3]), tuple(people[:5])

    def finish() -> EvidenceResult:
        return EvidenceResult(tuple(version_numbers), notices=tuple(notices))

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
        if outcome.keyword_only and "keyword_only" not in notices:
            notices.append("keyword_only")
        if budget.time_left() <= 0:
            return finish()
        if evidence_mode == "direct":
            if outcome.candidates:
                return _register_chunks(outcome.candidates[:8], deps, ledger, check_cancel, notices)
            if tried or not ledger.use_research():
                return finish()
            if date_from or date_to or people:
                tried.append("relax")
                date_from, date_to, people = None, None, ()
                continue
            found = explore(
                query,
                deps=deps,
                ledger=ledger,
                budget=budget,
                check_cancel=check_cancel,
                user_question=user_question,
            )
            return replace(found, notices=tuple(dict.fromkeys((*notices, *found.notices))))
        # 각 후보의 원문 몫을 나눠 긴 메일 8개도 단계 문맥에 들어가게 한다.
        limit = deps.llm.input_chars("qa_evidence")
        query_text = query[: max(0, limit // 5)]
        # 이번 턴 사용자 질문(후보 8): 근거 문장을 질문의 답에 맞춰 고르게 함께 준다.
        user_text = user_question[: max(0, limit // 5)]
        candidates = list(outcome.candidates[:8])
        headers = [
            attachment_header(c, row_header(c.row), deps.read, ledger, version_numbers, tool="find_evidence")
            for c in candidates
        ]
        overhead = len(json.dumps(headers, ensure_ascii=False)) + len(query_text) + len(user_text) + 1000
        share = max(0, (limit - overhead) // max(1, len(candidates)))
        candidates = [replace(c, text=c.text[:share]) for c in candidates]
        while True:
            payload = {
                **({"user_question": user_text} if user_text else {}),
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
            if not deps.read.rows([candidate.row.mail_id]):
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
        if numbers:
            images = register_images(deps, ledger, mails, check_cancel)
            return EvidenceResult(
                tuple([*version_numbers, *numbers]),
                images,
                tuple(notices),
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
            found = explore(
                query,
                deps=deps,
                ledger=ledger,
                budget=budget,
                check_cancel=check_cancel,
                user_question=user_question,
            )
            return replace(
                found,
                evidence=tuple([*version_numbers, *found.evidence]),
                notices=tuple(dict.fromkeys((*notices, *found.notices))),
            )
