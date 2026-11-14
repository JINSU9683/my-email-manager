"""완료 대화 요약과 실행 중 도구 메시지 축소. 근거 장부는 건드리지 않는다."""

import json
import re
from collections.abc import Callable, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from mailmgr.features.qa.domain.context import Turn, history_text, plan_compaction
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import QaLlm
from mailmgr.features.qa.reader import DATA_BANNER


def compact(
    turns: Sequence[Turn],
    *,
    llm: QaLlm,
    budget: Budget,
    check_cancel: Callable[[], None],
    fixed_chars: int = 0,
    summary: str = "",
    summary_upto_seq: int = 0,
) -> tuple[str, int]:
    selected = plan_compaction(
        turns,
        input_chars=llm.input_chars("qa_main"),
        fixed_chars=fixed_chars,
        summary=summary,
        summary_upto_seq=summary_upto_seq,
    )
    # 작은 문맥에서도 요약 호출 자체가 넘치지 않게 여러 번에 나눠 누적한다.
    remaining = list(selected)
    while remaining:
        check_cancel()
        if budget.time_left() <= 0:
            break
        limit = llm.input_chars("qa_compact") - 600
        batch = [remaining.pop(0)]
        while remaining and len(history_text([*batch, remaining[0]], summary=summary)) <= limit:
            batch.append(remaining.pop(0))
        message = history_text(batch, summary=summary)
        if len(message) > limit:
            # 메일 번호가 있는 출처 목록은 끝에 보존한다.
            half = max(0, (limit - 30) // 2)
            message = message[:half] + "\n중간 대화 생략\n" + message[-half:] if half else ""
        result = llm.call("qa_compact", [HumanMessage(message)], time_left=budget.time_left())
        check_cancel()
        if result.status != "done":
            raise RuntimeError("compact_failed")
        summary = result.text[:1500]
        summary_upto_seq = int(str(batch[-1].get("seq", 0)))
    return summary, summary_upto_seq


def message_chars(message: BaseMessage) -> int:
    return len(message.text) + (
        len(json.dumps(message.tool_calls, ensure_ascii=False)) if isinstance(message, AIMessage) else 0
    )


def trim_messages(messages: Sequence[BaseMessage], limit: int) -> list[BaseMessage]:
    result = list(messages)
    size = sum(message_chars(m) for m in result)
    for i, message in enumerate(result):
        if size <= limit:
            break
        if isinstance(message, ToolMessage):
            markers = " ".join(dict.fromkeys(re.findall(r"\[\d+\]", message.text)))
            text = DATA_BANNER + "\n이전 도구 결과 생략. 근거 번호는 계속 유효하다: " + markers
            if len(message.text) > len(text):
                result[i] = message.model_copy(update={"content": text})
                size -= len(message.text) - len(text)
        elif isinstance(message, AIMessage):
            trimmed = message.model_copy(
                update={"content": "", "tool_calls": [{**c, "args": {}} for c in message.tool_calls]}
            )
            result[i] = trimmed
            size -= message_chars(message) - message_chars(trimmed)
    return result
