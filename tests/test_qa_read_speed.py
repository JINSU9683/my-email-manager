"""질문 읽기(QaReader)의 시작일 범위: 옛 중첩 SQL과의 결과 비교, 다시 계산하는 때, 회사 규모 속도."""

from __future__ import annotations

import sqlite3
import statistics
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.test_quote_links import legacy_eligible_since, seed_random_quotes
from mailmgr.app.assembly import open_chat_store, open_store
from mailmgr.app.config import Settings
from mailmgr.app.qa import build_runner
from mailmgr.app.qa_api import make_router
from mailmgr.app.qa_read import QaReader
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.config.start_date import cutoff_literal, load_cutoff, save_start_date
from mailmgr.core.store import Store
from mailmgr.core.store.quote_links import representative_carriers
from mailmgr.features.ingestion.contacts import backfill_contacts
from mailmgr.features.ingestion.qa_read import mail_relation
from mailmgr.features.qa.ports import MailQuery
from mailmgr.features.triage.mailbox import mailbox_states
from qa_speed_support import OWNER, CompanyMail, seed_company_mail, seed_conversation
from test_waves_speed import _seed_mixed_fixture


class LegacyReader(QaReader):
    """고치기 전 대상 CTE(비교 기준선): 조회마다 i.id IN (eligible_since(...))를 중첩한다."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        cutoff = load_cutoff(self.config)
        self._cte = (
            "WITH target AS NOT MATERIALIZED (SELECT i.*,s.state FROM ("  # noqa: S608
            + mail_relation()
            + ") i JOIN ("
            + mailbox_states()
            + ") s ON s.mail_id=i.id"
            + (f" WHERE i.id IN ({legacy_eligible_since(cutoff_literal(cutoff))})" if cutoff else "")
            + ") "
        )

    def _scope_args(self) -> tuple[str, ...]:
        return ()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as value:
        save_profile(value.config, Profile(("홍길동",), (OWNER, "a@co.kr")))
        yield value


def _complete(conn: sqlite3.Connection) -> None:
    """메일·인용만 있는 저장소에 스레드·받는 사람·본문·서명·주소록을 채운다."""
    # 문서 경로를 만들 수 없는 빈 시각만 없앤다(빈 received_at은 보낸 시각이 있으면 남긴다).
    conn.execute("UPDATE mail SET sent_at=NULL WHERE sent_at=''")
    conn.execute("UPDATE mail SET received_at=NULL WHERE received_at='' AND sent_at IS NULL")
    ids = [int(row[0]) for row in conn.execute("SELECT id FROM mail")]
    conn.executemany("INSERT INTO thread(id,title) VALUES (?,?)", [(t, f"스레드 {t}") for t in range(1, 6)])
    conn.executemany(
        "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')",
        [(mid, mid % 5 + 1) for mid in ids],
    )
    conn.executemany(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
        [
            (mid, seq, kind, f"사람 {seq}", address)
            for mid in ids
            for seq, (kind, address) in enumerate((("to", OWNER), ("cc", f"r{mid % 7}@v.example")))
        ],
    )
    conn.executemany(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version,signature_md)"
        " VALUES (?,'plain','과제 안내',1,?)"
        " ON CONFLICT(mail_id) DO UPDATE SET new_body_md='과제 안내',signature_md=excluded.signature_md",
        [(mid, f"볼트모빌리티㈜ 개발{mid % 3}팀") for mid in ids],
    )
    backfill_contacts(conn)


def _everything(reader: QaReader) -> dict[str, Any]:
    """시작일 범위를 거치는 읽기 함수의 결과."""
    ids = [int(row[0]) for row in reader.conn.execute("SELECT id FROM mail")]
    everyone = [str(row[0]) for row in reader.conn.execute("SELECT address FROM contact ORDER BY address")]
    queries = (
        MailQuery(),
        MailQuery(sender="u1"),
        MailQuery(recipient="me", date_from="2025-01-01"),
        MailQuery(state="record_only"),
        MailQuery(thread_ids=(1, 2)),
    )
    return {
        "rows": reader.rows([*ids, 9999]),
        "matching": [sorted(reader.mail_ids_matching(q)) for q in queries],
        "count": [reader.count_mails(q) for q in queries],
        "list": [reader.list_mails(q, limit=50) for q in queries],
        "group": [reader.group_mails(MailQuery(), by) for by in ("sender", "sender_domain", "date")],
        "details": reader.mail_details(ids),
        "domains": reader.mention_domains(["과제"]),
        "in_scope": [reader._in_scope(address) for address in everyone],
        "contact": [reader.contact(address) for address in everyone],
        "contacts": reader.contacts("볼트모빌리티", 50),
        "identity": reader.identity(),
        "status": [reader.thread_status(mid) for mid in ids],
        "text": [reader.mail_text(mid) for mid in ids],
        "paths": [reader.okf_mail_path(mid) for mid in ids],
        "names": reader.okf_names(include_virtual=True),
        "unreplied": reader.unreplied_candidates(days=5000),
    }


@pytest.mark.parametrize(
    "start", [None, date(2024, 2, 1), date(2026, 1, 1), date(2026, 4, 10), date(2027, 1, 1)]
)
@pytest.mark.parametrize("seed", ["mixed", 1, 2, 3])
def test_reads_equal_legacy_nested_scope(store: Store, seed: str | int, start: date | None) -> None:
    with store.batch() as conn:
        if isinstance(seed, int):
            seed_random_quotes(conn, seed)
        else:
            _seed_mixed_fixture(conn)
        _complete(conn)
    save_start_date(store.config, start)
    with closing(store.reader()) as conn:
        actual = _everything(QaReader(conn, store.data_dir, store.config))
        expected = _everything(LegacyReader(conn, store.data_dir, store.config))
    for name, value in expected.items():
        assert actual[name] == value, name


def _carrier_queries(conn: sqlite3.Connection, read: Callable[[], object]) -> int:
    """읽는 동안 인용 사슬을 훑은 조회 수."""
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        read()
    finally:
        conn.set_trace_callback(None)
    return sum("body_block" in sql and "RECURSIVE" in sql for sql in seen)


def test_carriers_are_walked_once_until_the_store_changes(store: Store) -> None:
    """인용 사슬은 리더마다 한 번만 훑고, 다른 연결이 커밋하면 다음 조회부터 새 결과를 쓴다."""
    with store.batch() as conn:
        _seed_mixed_fixture(conn)
        _complete(conn)
    save_start_date(store.config, date(2026, 1, 1))
    with closing(store.reader()) as conn:
        reader = QaReader(conn, store.data_dir, store.config)

        def visible() -> list[int]:
            return [row.mail_id for row in reader.rows(range(10, 18))]

        assert _carrier_queries(conn, lambda: (visible(), reader.identity(), reader.thread_status(4))) == 1
        # 12는 시작일 전 실제 메일 5만 싣는다.
        assert visible() == [10, 11, 13, 16, 17]
        with store.batch() as writer:
            writer.execute(
                "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id)"
                " VALUES (9,0,'quote','인용',12)"
            )
        assert _carrier_queries(conn, lambda: visible()) == 1
        assert visible() == [10, 11, 12, 13, 16, 17]
        # 실은 메일이 제외되면 그 메일로만 들어온 복원 메일도 빠진다.
        with store.batch() as writer:
            writer.execute("INSERT INTO triage_override VALUES (4,'excluded','now')")
        assert visible() == [12, 13]


def test_no_start_date_never_walks_carriers(store: Store) -> None:
    with store.batch() as conn:
        _seed_mixed_fixture(conn)
        _complete(conn)
    with closing(store.reader()) as conn:
        reader = QaReader(conn, store.data_dir, store.config)
        assert _carrier_queries(conn, lambda: (reader.rows([10, 12]), reader.identity())) == 0


@pytest.fixture(scope="module")
def company(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Store, CompanyMail, int]]:
    root = tmp_path_factory.mktemp("company")
    with closing(open_store(root / "data", root / "config")) as store:
        save_profile(store.config, Profile(("홍길동",), (OWNER,)))
        save_start_date(store.config, date(2026, 1, 1))
        with store.batch() as conn:
            mail = seed_company_mail(conn)
        with closing(open_chat_store(store.data_dir, store.config.config_dir)) as chat:
            conversation = seed_conversation(chat, mail)
        yield store, mail, conversation


def _median_s(read: Callable[[], object], repeat: int = 3) -> float:
    times = []
    for _ in range(repeat):
        started = time.perf_counter()
        read()
        times.append(time.perf_counter() - started)
    return statistics.median(times)


@pytest.mark.timing
def test_conversation_reads_answer_within_a_second_at_company_scale(
    company: tuple[Store, CompanyMail, int],
) -> None:
    """메일 3,755통·인용 사슬이 긴 저장소에서 대화 읽기와 문맥 조회가 각각 1초 안에 답한다."""
    store, mail, conversation = company
    settings = Settings(data_dir=store.data_dir, config_dir=store.config.config_dir)
    runtime = SearchRuntime(settings)
    runner = build_runner(settings, runtime)
    app = FastAPI()
    app.include_router(make_router(lambda: store, lambda: runner))
    try:
        client = TestClient(app)
        url = f"/api/qa/conversations/{conversation}"
        value = client.get(url).json()
        cards = [c["mail"] for turn in value["turns"] for c in turn["citations"]]
        assert len(cards) == 36
        # 실제 메일 1~30과 사슬 밖 복원 메일만 기간 밖이다.
        assert {card["mail_id"] for card in cards if card["gone"]} == {
            card["mail_id"] for card in cards if card["mail_id"] <= 30 or card["mail_id"] > mail.real + 1800
        }
        assert client.get(url + "/context").json()["tokens"] > 0
        assert _median_s(lambda: client.get(url)) < 1.0
        assert _median_s(lambda: client.get(url + "/context")) < 1.0
    finally:
        runner.close()
        runtime.close()


@pytest.mark.timing
def test_question_tools_read_fast_at_company_scale(company: tuple[Store, CompanyMail, int]) -> None:
    """대표 질문 도구의 읽기가 새 리더에서도 각각 1초 안에 끝난다."""
    store, mail, _ = company
    with closing(store.reader()) as conn:

        def reader() -> QaReader:
            return QaReader(conn, store.data_dir, store.config)

        reads: dict[str, Callable[[], object]] = {
            "rows": lambda: reader().rows(mail.mixed(300)),
            "list_mails": lambda: reader().list_mails(MailQuery(sender="u7")),
            "group_mails": lambda: reader().group_mails(MailQuery(), "sender"),
            "thread_status": lambda: reader().thread_status(700),
            "mention_domains": lambda: reader().mention_domains(["과제"]),
            "identity": lambda: reader().identity(),
            "contacts": lambda: reader().contacts("볼트모빌리티", 8),
            "okf_names": lambda: reader().okf_names(include_virtual=True),
            "representative_carriers": lambda: representative_carriers(conn),
        }
        slow = {name: seconds for name, read in reads.items() if (seconds := _median_s(read)) >= 1.0}
        assert not slow
