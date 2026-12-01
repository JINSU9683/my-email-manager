"""이전 턴을 모델에 전달하는 글과 오래된 턴의 요약 대상 계산."""

import json
import re
from collections.abc import Mapping, Sequence

Turn = Mapping[str, object]


def history_text(turns: Sequence[Turn], *, summary: str = "", summary_upto_seq: int = 0) -> str:
    """완료 턴의 질문·답·출처만 만든다. 이미 요약한 seq까지는 summary로 대신한다."""
    parts = [summary] if summary else []
    for turn in turns:
        if turn.get("status") != "done" or int(str(turn.get("seq", 0))) <= summary_upto_seq:
            continue
        parts.append(f"질문: {turn.get('question', '')}")
        if turn.get("outcome") == "unknown":
            parts.append("답변: 근거를 찾지 못함")
            continue
        answer = re.sub(r"\[(\d+)\]\(#cite-\d+(?:-\d+)?\)", r"[\1]", str(turn.get("answer_md", "")))
        parts.append(f"답변: {answer}")
        citations = turn.get("citations", [])
        if isinstance(citations, (list, tuple)) and citations:
            descriptors = [
                {k: c[k] for k in ("number", "kind", "mail_id", "header", "mail", "query") if k in c}
                for c in citations
                if isinstance(c, Mapping)
            ]
            parts.append("출처: " + json.dumps(descriptors, ensure_ascii=False))
    return "\n".join(parts)
