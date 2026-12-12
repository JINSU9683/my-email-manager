"""질문 읽기 속도 시험의 합성 회사 규모 저장소와 질문 대화."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mailmgr.core.store import Store
from mailmgr.features.ingestion.contacts import backfill_contacts
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.domain.answer import Answer, Citation, Excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.transcript import Transcript
from test_waves_speed import _seed_company_scale

OWNER = "u1@co.kr"


@dataclass(frozen=True)
class CompanyMail:
    real: int
    restored: int

    def mixed(self, count: int, start: int = 0) -> list[int]:
        """실제 메일과 복원 메일을 번갈아 고른 번호."""
        return [
            (start + i * 37) % self.real + 1
            if i % 2 == 0
            else self.real + (start + i * 41) % self.restored + 1
            for i in range(count)
        ]


def seed_company_mail(conn: sqlite3.Connection) -> CompanyMail:
    """가져오기 속도 시험의 회사 규모 메일·인용 사슬에 스레드 1,098개·받는 사람·본문·서명을 더한다."""
    real_n, rest_n = _seed_company_scale(conn, all_done=True)
    total = real_n + rest_n
    conn.executemany(
        "INSERT INTO thread(id,title) VALUES (?,?)", [(tid, f"스레드 {tid}") for tid in range(1, 1099)]
    )
    conn.executemany(
        "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')",
        [(mid, mid % 1098 + 1) for mid in range(1, total + 1)],
    )
    conn.executemany(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
        [
            (mid, seq, "to" if seq < 2 else "cc", f"받는 사람 {n}", f"u{n}@co.kr")
            for mid in range(1, total + 1)
            for seq in range(4)
            for n in [(mid * 7 + seq * 13) % 50]
        ],
    )
    filler = "합성 본문 문장입니다. " * 80
    conn.execute(
        "UPDATE mail_body SET new_body_md='과제 ' || (mail_id % 40) || ' 일정 안내. ' || ?,"
        "signature_md='볼트모빌리티㈜ 개발' || (mail_id % 9) || '팀'",
        (filler,),
    )
    # 인용 글은 실제로 길다. 뒤 칸(quoted_mail_id)을 행에서 읽는 조회가 느려지는 것을 드러낸다.
    conn.execute("UPDATE body_block SET text_md=?", ("인용한 긴 본문 문장입니다. " * 500,))
    backfill_contacts(conn)
    return CompanyMail(real_n, rest_n)


def seed_conversation(
    chat: Store, mail: CompanyMail, *, turns: int = 3, citations: int = 12, messages: int = 12
) -> int:
    """출처가 턴마다 수십 개이고 도구 결과 메시지가 메일을 가리키는 대화 하나."""
    cid: int | None = None
    for turn in range(turns):
        with chat.batch() as conn:
            cid, tid = persistence.create_turn(conn, f"합성 질문 {turn}", conversation_id=cid)
            ids = mail.mixed(citations, turn * 101)
            cites = tuple(
                Citation(n, "mail", mid, excerpts=(Excerpt(0, "근거", "", "mail", "new", None, None),))
                for n, mid in enumerate(ids, 1)
            )
            answer = Answer("합성 답변", cites, (), "answered", 0)
            assert persistence.finish_turn(conn, tid, answer, mail_exists=lambda _mid: True)
            ledger = Ledger()
            values: list[Any] = [HumanMessage(f"새 질문: 합성 질문 {turn}")]
            sources: list[list[int]] = [[]]
            for number in range(messages):
                found = mail.mixed(8, turn * 211 + number * 17)
                for mid in found:
                    ledger.add_meta(mid, {})
                call = dict(id=f"c{turn}-{number}", name="sh", args={"cmd": "ls"})
                values += [AIMessage("", tool_calls=[call]), ToolMessage("목록", tool_call_id=call["id"])]
                sources += [[], found]
            values.append(AIMessage("합성 답변"))
            sources.append(ids)
            Transcript().append(
                conn, cid, tid, values, sources, ledger_state={"observed": [], "evidence": []}
            )
    assert cid is not None
    return cid
