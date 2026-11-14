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


def plan_compaction(
    turns: Sequence[Turn],
    *,
    input_chars: int,
    fixed_chars: int = 0,
    summary: str = "",
    summary_upto_seq: int = 0,
) -> tuple[Turn, ...]:
    """70% 초과 시 50% 이하까지 뺄 오래된 완료 턴을 반환한다(최근 턴은 보존).

    fixed_chars는 시스템·도구 설명·새 질문 길이의 합이다. 반환한 턴과 기존 summary를
    qa_compact에 보내고, 1,500자 이내 결과와 마지막 seq를 저장하는 일은 호출자가 맡는다.
    """
    active = [t for t in turns if t.get("status") == "done" and int(str(t.get("seq", 0))) > summary_upto_seq]
    if fixed_chars + len(history_text(active, summary=summary)) <= input_chars * 0.7:
        return ()
    selected: list[Turn] = []
    for index, turn in enumerate(active[:-1]):
        selected.append(turn)
        if fixed_chars + len(history_text(active[index + 1 :], summary=summary)) <= input_chars * 0.5:
            break
    return tuple(selected)
