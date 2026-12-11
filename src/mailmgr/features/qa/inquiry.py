"""구조화 미회신 후보 중 실제 답을 요구하는 문의만 고른다."""

import json
from collections.abc import Callable
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.explore import DATA_BANNER, row_header
from mailmgr.features.qa.ports import Deps, InquiryResult, MailRow
from mailmgr.features.qa.report import localize_dates


def _parse(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict) or not isinstance(value.get("mails"), list):
        raise ValueError("invalid_inquiry")
    return value


def unreplied(
    *,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
    days: int = 30,
    limit: int = 50,
) -> InquiryResult:
    check_cancel()
    if not deps.read.identity().addresses:
        return InquiryResult(notices=("no_identity",))
    days, limit = max(1, min(days, 365)), max(0, min(limit, 50))
    candidates = deps.read.unreplied_candidates(days=days, limit=60)[:60]
    selected: list[MailRow] = []
    notices: list[str] = []
    unchecked = 0
    start = 0
    while start < len(candidates):
        check_cancel()
        if budget.time_left() <= 0:
            notices.append("inquiry_partial")
            break
        batch = candidates[start : start + 10]
        while True:
            payload = {
                "mails": [
                    dict(n=start + i + 1, header=row_header(c.row), body=c.body[:1500])
                    for i, c in enumerate(batch)
                ]
            }
            message = DATA_BANNER + "\n" + json.dumps(localize_dates(payload), ensure_ascii=False)
            if len(message) + 500 <= deps.llm.input_chars("qa_inquiry"):
                break
            if len(batch) <= 1:
                # 원문을 잘라 판정을 바꾸지 않고 문맥이 너무 작은 설정을 알린다.
                raise ValueError("inquiry_context_limit")
            batch = batch[:-1]
        start += len(batch)
        try:
            result = deps.llm.call(
                "qa_inquiry",
                [HumanMessage(message)],
                validate=_parse,
                time_left=budget.time_left(),
            )
            check_cancel()
            if result.status != "done":
                unchecked += len(batch)
                continue
            parsed = _parse(result.text)
        except (ValueError, TypeError):
            unchecked += len(batch)
            continue
        decisions: dict[int, bool] = {}
        for item in parsed["mails"]:
            if isinstance(item, dict) and type(item.get("n")) is int:
                n = item["n"]
                decisions[n] = item.get("inquiry") is True if n not in decisions else False
        selected.extend(c.row for i, c in enumerate(batch, start - len(batch) + 1) if decisions.get(i, False))
    rows = tuple(sorted(selected, key=lambda r: (r.date or "", r.mail_id), reverse=True)[:limit])
    query = ledger.add_query(
        "list_unreplied", {"days": days, "limit": limit}, len(rows), mail_ids=[r.mail_id for r in rows]
    )
    numbers = (query, *(ledger.add_meta(r.mail_id, row_header(r)) for r in rows))
    return InquiryResult(rows, numbers, tuple(notices), unchecked)
