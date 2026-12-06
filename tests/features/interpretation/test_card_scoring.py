"""카드 평가의 분모·일대일 맞춤·원문 노출 경계를 합성 자료로 확인한다."""

import json
import runpy
import sqlite3
from pathlib import Path

import pytest

from . import card_scoring as scoring


def item(text="예산 승인", message_id=1, **extra):
    return {"text": text, "message_id": message_id, **extra}


def gold_payload():
    return {
        "version": 1,
        "cards": [
            {
                "thread": "invented-thread",
                "state": "open",
                "roles": {"invented-mail": "request"},
                "decisions": [item(message_id="invented-mail")],
                "changes": [],
                "action_items": [],
                "hard": False,
                "note": "",
            }
        ],
        "states": {"invented-thread": "open"},
    }


@pytest.fixture
def card_db(tmp_path):
    from mailmgr.app.assembly import open_store

    store = open_store(tmp_path / "data")
    try:
        yield store.writer
    finally:
        store.close()


def test_match_items_ignores_mail_but_requires_same_card_and_kind(card_db):
    assert scoring.match_items([item()], [item(message_id=2)]) == (1, 1, 1)
    assert scoring.match_items([item()], [item("기차 운행")]) == (0, 1, 1)
    assert scoring.match_items([item()], [item("예산을 승인했습니다")]) == (1, 1, 1)
    # 같은 정답 하나를 중복 출력 두 개에 맞추면 안 된다.
    assert scoring.match_items([item()], [item(), item()]) == (1, 1, 2)
    assert scoring.match_items([item("합니다")], [item("합니다")]) == (0, 1, 1)

    card_db.executescript("""
        INSERT INTO thread(id) VALUES (1),(2);
        INSERT INTO mail(id,created_at) VALUES (11,'2025-01-01'),(21,'2025-01-01');
        INSERT INTO thread_member VALUES (11,1,NULL,'root',0),(21,2,NULL,'root',0);
        INSERT INTO thread_card(thread_id,status,method,input_hash,created_at)
        VALUES (1,'done','llm','a','2025-01-01'),(2,'done','llm','b','2025-01-01');
        INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote)
        VALUES (1,0,'change','예산 승인',11,'합성 근거'),(2,0,'decision','예산 승인',21,'합성 근거');
    """)
    payload = gold_payload()
    gold = scoring.Gold(tuple(payload["cards"]), payload["states"])
    got = scoring.evaluate_cards(card_db, gold, {"invented-mail": 11}, {"invented-thread": 1}, [])
    assert got["decision"] == {"precision": 0, "recall": 0, "adjusted": 0}


def test_items_outside_card_input_are_excluded_and_counted(card_db):
    card_db.executescript("""
        INSERT INTO thread(id) VALUES (1),(2),(3),(4);
        INSERT INTO mail(id,created_at) VALUES
            (11,'2025-01-01'),(12,'2025-01-01'),(21,'2025-01-01'),
            (31,'2025-01-01'),(41,'2025-01-01'),(42,'2025-01-01');
        INSERT INTO thread_member VALUES
            (11,1,NULL,'root',0),(12,1,11,'in_reply_to',1),(21,2,NULL,'root',0),
            (31,3,NULL,'root',0),(41,4,NULL,'root',0);
        INSERT INTO thread_card(thread_id,status,method,input_hash,created_at)
        VALUES (1,'done','llm','a','2025-01-01'),(2,'failed','llm','b','2025-01-01');
        INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)
        VALUES (1,11,'','request','a'),(1,41,'','request','b');
        INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote,item_state)
        VALUES (1,0,'decision','물품 구매',11,'합성 근거',''),
               (1,1,'change','창고 이전',11,'합성 근거',''),
               (1,2,'action','의자 조립',11,'합성 근거','done'),
               (1,3,'action','화분 교체',11,'합성 근거','open');
    """)
    cards = []
    for thread, inside, outside in (
        ("done", "reply", "split"),
        ("failed", "failed-root", "split"),
        ("missing", "missing-root", "unthreaded"),
    ):
        cards.append(
            {
                "thread": thread,
                "roles": {inside: "request", outside: "request"},
                "decisions": [item("물품 구매", inside), item("전구 선택", outside)],
                "changes": [item("창고 이전", inside), item("회의 날짜", outside)],
                "action_items": [
                    item("의자 조립", inside, state="done", owner="", due=""),
                    item("화분 교체", outside, state="done", owner="", due=""),
                ],
            }
        )
    cards[0]["roles"]["starter"] = "request"
    gold = scoring.Gold(tuple(cards), {"done": "resolved", "failed": "open", "missing": "resolved"})
    mapping = {
        "starter": 11,
        "reply": 12,
        "failed-root": 21,
        "missing-root": 31,
        "split": 41,
        "unthreaded": 42,
    }
    got = scoring.evaluate_cards(card_db, gold, mapping, {"done": 1, "failed": 2, "missing": 3}, [])

    assert got["decision"] == {"precision": 1, "recall": 1 / 3, "adjusted": 0}
    assert got["change"] == {"precision": 1, "recall": 1 / 3, "adjusted": 0}
    assert got["action"] == {"precision": 0.5, "recall": 1 / 3, "state_agreement": 1}
    assert got["role_accuracy"] == 0.25
    assert got["excluded"] == {"decision": 3, "change": 3, "action": 3, "roles": 3}
    assert got["state"] == {
        "open_as_open": 0,
        "open_total": 1,
        "resolved_as_open": 0,
        "resolved_total": 2,
        "unknown": 3,
    }


def test_image_located_items_are_excluded_from_recall_and_counted(card_db):
    card_db.executescript("""
        INSERT INTO thread(id) VALUES (1);
        INSERT INTO mail(id,created_at) VALUES (11,'2025-01-01');
        INSERT INTO thread_member VALUES (11,1,NULL,'root',0);
        INSERT INTO thread_card(thread_id,status,method,input_hash,created_at)
        VALUES (1,'done','llm','a','2025-01-01');
        INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote,item_state)
        VALUES (1,0,'decision','예산 승인',11,'합성 근거',''),
               (1,1,'change','마감 연기',11,'합성 근거',''),
               (1,2,'action','의자 조립',11,'합성 근거','done'),
               (1,3,'action','화분 교체',11,'합성 근거','open');
    """)
    payload = gold_payload()
    card = payload["cards"][0]
    mid = "invented-mail"
    card["decisions"].extend(
        [item("전구 선택", mid, location="image"), item("가격 조정", "outside", location="new_body")]
    )
    card["changes"] = [item("마감 연기", mid, location="attachment")]
    card["action_items"] = [
        item("의자 조립", mid, location="new_body", state="done", owner="", due=""),
        item("화분 교체", mid, location="image", state="done", owner="", due=""),
    ]
    gold = scoring.Gold(tuple(payload["cards"]), payload["states"])
    got = scoring.evaluate_cards(card_db, gold, {mid: 11}, {"invented-thread": 1}, [])

    assert got["excluded"] == {"decision": 1, "change": 0, "action": 0, "roles": 0}
    assert got["excluded_location"] == {"decision": 1, "change": 1, "action": 1}
    assert got["decision"] == {"precision": 1, "recall": 1, "adjusted": 0}
    assert got["change"] == {"precision": 0, "recall": 0, "adjusted": 0}
    assert got["action"] == {"precision": 0.5, "recall": 1, "state_agreement": 1}


@pytest.mark.parametrize("version", [1, 2])
def test_load_gold_accepts_v2_location_and_rejects_unknown_location(tmp_path, version):
    path = tmp_path / "gold.json"
    payload = gold_payload()
    payload["version"] = version
    card = payload["cards"][0]
    mid = "invented-mail"
    card["decisions"].append(item("전구 선택", mid, location="image"))
    card["changes"] = [item("마감 연기", mid, location="attachment")]
    card["action_items"] = [item("의자 조립", mid, location="new_body", state="done", owner="", due="")]
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert scoring.load_gold(path).cards == (card,)

    for rows in (card["decisions"], card["changes"], card["action_items"]):
        row = rows[-1]
        location = row["location"]
        for invalid in ("quote", None):
            row["location"] = invalid
            path.write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(ValueError, match=r"^gold_invalid$"):
                scoring.load_gold(path)
        row["location"] = location


def test_card_quality_reads_gold_file_from_env(card_db, tmp_path, monkeypatch):
    from .test_card_quality import _measure, _numeric

    sample = tmp_path / "sample"
    sample.mkdir()
    gold = sample / "selected_gold.json"
    gold.write_text(json.dumps({"version": 2, "cards": [], "states": {}}), encoding="utf-8")
    (sample / "messages.jsonl").touch()
    report = tmp_path / "numbers.json"
    monkeypatch.setenv("MAILMGR_CARD_EVAL_GOLD", gold.name)
    monkeypatch.setenv("MAILMGR_CARD_EVAL_QA", "[]")
    monkeypatch.setenv("MAILMGR_CARD_EVAL_RESULT", str(report))
    monkeypatch.delenv("MAILMGR_CARD_EVAL_ADJUST", raising=False)

    data = tmp_path / "data"
    measured = _measure(data, sample)
    assert measured["excluded_location"] == {"decision": 0, "change": 0, "action": 0}
    assert measured["detail"] == {"empty": 0, "average_chars": 0, "clipped": 0, "failed": 0}
    assert measured["seconds"]["thread_card_detail"] == {"seconds": 0, "calls": 0}
    assert _numeric(measured)
    assert json.loads(report.read_text(encoding="utf-8")) == measured

    before = gold.read_bytes()
    monkeypatch.setenv("MAILMGR_CARD_EVAL_RESULT", str(gold))
    with pytest.raises(ValueError):
        _measure(data, sample)
    assert gold.read_bytes() == before


def test_detail_metrics_count_actual_clipping_including_sentence_boundary(card_db):
    card_db.executescript("""
        INSERT INTO thread(id) VALUES (1),(2),(3),(4),(5);
        INSERT INTO ai_run(id,stage,endpoint,model,prompt_version,params,started_at,finished_at)
        VALUES (1,'thread_card_detail','fake','fake','1','{"detail_clipped":1}',
                  '2026-01-01T00:00:01','2026-01-01T00:00:03'),
               (2,'thread_card_detail','fake','fake','1','{}',
                  '2026-01-01T00:00:03','2026-01-01T00:00:06');
        INSERT INTO thread_card(thread_id,status,method,detail,input_hash,detail_hash,created_at)
        VALUES (1,'done','llm','확인함.', 'a','a','2026-01-01'),
               (2,'done','llm','', 'b','b','2026-01-01'),
               (3,'done','llm',printf('%600s','x'), 'c','c','2026-01-01'),
               (4,'failed','llm','', 'd','','2026-01-01'),
               (5,'done','rule','', 'e','','2026-01-01');
    """)
    got = scoring.evaluate_cards(card_db, scoring.Gold((), {}), {}, {}, [])
    assert got["detail"] == {"empty": 2, "average_chars": 604 / 4, "clipped": 1, "failed": 1}
    assert got["seconds"]["thread_card_detail"] == {"seconds": 5, "calls": 2}


def test_match_items_uses_maximum_one_to_one_matching():
    # 첫 정답을 첫 출력에 탐욕적으로 연결하면 두 번째 정답을 놓친다.
    gold = [item("예산 승인 일정"), item("예산")]
    got = [item("예산 승인"), item("일정")]
    assert scoring.match_items(gold, got) == (2, 2, 2)


@pytest.mark.parametrize(
    "counts,want",
    [((0, 0, 0), (0.0, 0.0)), ((0, 2, 0), (0.0, 0.0)), ((0, 0, 2), (0.0, 0.0)), ((1, 2, 4), (0.25, 0.5))],
)
def test_precision_recall_with_empty_sides(counts, want):
    assert scoring.precision_recall(counts) == want


def test_state_confusion_counts():
    gold = {1: "open", 2: "open", 3: "resolved", 4: "resolved", 5: "resolved"}
    got = {1: "open", 2: "unknown", 3: "open", 4: "resolved"}
    assert scoring.state_confusion(gold, got) == {
        "open_as_open": 1,
        "open_total": 2,
        "resolved_as_open": 1,
        "resolved_total": 3,
        "unknown": 2,
    }


def test_answer_coverage_separates_citable_and_guidance_text():
    cards = [
        {
            "mails": [{"mail_id": 1, "line": "한줄단서"}],
            "summary": "요약단서",
            "items": [
                {"kind": "decision", "text": "승인단서", "quote": "인용단서"},
                {"kind": "result", "text": "결과단서", "quote": ""},
            ],
        },
        {"mails": [{"mail_id": 2, "line": ""}], "items": [], "summary": ""},
        {"mails": [{"mail_id": 3, "line": ""}], "summary": "무관단서", "items": []},
    ]
    questions = [
        {
            "mail_ids": [1, 2],
            "must_contain": ["승인단서", "인용단서", "결과단서", "요약단서", "한줄단서", "무관단서"],
        },
        {"mail_ids": [1, 99], "must_contain": ["없음"]},
        {"mail_ids": [], "must_contain": ["없음"]},
    ]
    assert scoring.answer_coverage(questions, cards) == {
        "citable": 0.5,
        "with_guidance": 5 / 6,
        "questions": 1,
    }
    assert scoring.answer_coverage(questions, cards, kinds=("decision",)) == {
        "citable": 2 / 6,
        "with_guidance": 4 / 6,
        "questions": 1,
    }
    assert scoring.answer_coverage([], cards) == {"citable": 0.0, "with_guidance": 0.0, "questions": 0}


@pytest.mark.parametrize(
    "field,value",
    [("role", "invalid"), ("state", "unknown"), ("action_state", "resolved"), ("version", 3), ("hard", 1)],
)
def test_load_gold_rejects_unknown_role_or_state(tmp_path, field, value):
    payload = gold_payload()
    card = payload["cards"][0]
    if field == "role":
        card["roles"]["invented-mail"] = value
    elif field == "action_state":
        card["action_items"] = [item(message_id="invented-mail", owner="", due="", state=value)]
    elif field == "version":
        payload["version"] = value
    else:
        card[field] = value
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match=r"^gold_invalid$"):
        scoring.load_gold(path)


def test_load_gold_accepts_sample_contract_without_results(tmp_path):
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(gold_payload()), encoding="utf-8")
    got = scoring.load_gold(path)
    assert len(got.cards) == 1
    assert got.states == {"invented-thread": "open"}


def test_sample_mapping_prefers_real_mail_and_starter_thread(tmp_path):
    messages = [
        {
            "id": "later",
            "thread_id": "invented-thread",
            "internet_message_id": "<late>",
            "sent_at": "2025-03-01T10:00:00Z",
        },
        {
            "id": "first",
            "thread_id": "invented-thread",
            "internet_message_id": " <FIRST> ",
            "sent_at": "2025-03-01T09:00:00Z",
        },
    ]
    (tmp_path / "messages.jsonl").write_text("\n".join(map(json.dumps, messages)), encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE mail(id INTEGER, internet_message_id TEXT, is_restored INTEGER);
        CREATE TABLE thread_member(mail_id INTEGER, thread_id INTEGER);
        INSERT INTO mail VALUES (1,'<first>',0),(9,'<FIRST>',1),(2,'<late>',0);
        INSERT INTO thread_member VALUES (1,10),(9,90),(2,20);
    """)
    mapping, threads = scoring.sample_mapping(tmp_path / "messages.jsonl", conn)
    assert mapping == {"first": 1, "later": 2}
    assert threads == {"invented-thread": 10}
    qa = tmp_path / "questions.json"
    qa.write_text(
        json.dumps(
            [
                {
                    "id": "invented-q",
                    "type": "fact",
                    "question": "합성 질문",
                    "evidence": [{"message_id": "first"}, {"message_id": "<LATE>"}],
                    "must_contain": ["숫자", 42],
                }
            ]
        ),
        encoding="utf-8",
    )
    assert scoring.load_questions([qa], conn) == [{"mail_ids": [1, 2], "must_contain": ["숫자", 42]}]
    conn.close()


def test_dump_card_lines_pairs_with_existing_summary(tmp_path):
    module = runpy.run_path(str(Path(__file__).resolve().parents[3] / "poc" / "blind_pairs.py"))
    dump, make = module["dump"], module["make"]

    conn = sqlite3.connect(tmp_path / "mail.db")
    conn.executescript("""
        CREATE TABLE thread_card(thread_id INTEGER,status TEXT);
        CREATE TABLE thread_card_mail(thread_id INTEGER,mail_id INTEGER,line TEXT);
        CREATE TABLE mail(id INTEGER,subject TEXT);
        CREATE TABLE mail_body(mail_id INTEGER,new_body_md TEXT);
        CREATE TABLE mail_interpretation(mail_id INTEGER,status TEXT,summary TEXT);
        INSERT INTO thread_card VALUES (1,'done'),(2,'failed');
        INSERT INTO thread_card_mail VALUES (1,11,'새 한 줄'),(1,12,''),(2,13,'실패 줄');
        INSERT INTO mail VALUES (11,'합성 제목'),(12,''),(13,'');
        INSERT INTO mail_body VALUES (11,'합성 본문'),(12,''),(13,'');
        INSERT INTO mail_interpretation VALUES (11,'done','옛 요약');
    """)
    conn.close()
    card, old = tmp_path / "card.jsonl", tmp_path / "old.jsonl"
    assert dump(tmp_path, "card_line", card) == 1
    assert dump(tmp_path, "summary", old) == 1
    assert json.loads(card.read_text(encoding="utf-8")) == {
        "id": "11",
        "context": "합성 제목\n합성 본문",
        "text": "새 한 줄",
    }
    assert make(old, card, 1, 1, tmp_path / "pairs") == 1


def test_evaluation_counts_missing_cards_and_adjustments(tmp_path, monkeypatch):
    from mailmgr.app.assembly import open_store

    store = open_store(tmp_path / "data")
    conn = store.writer
    conn.executescript("""
        INSERT INTO thread(id,title) VALUES (1,'합성'),(2,'합성'),(3,'합성');
        INSERT INTO mail(id,internet_message_id,created_at) VALUES (11,'<invented>','2025-01-01');
        INSERT INTO thread_member VALUES (11,1,NULL,'root',0);
        INSERT INTO thread_card(thread_id,status,method,summary,state,input_hash,created_at,dropped,truncated)
        VALUES (1,'done','llm','요약단서','open','a','2025-01-01',1,1),
               (2,'failed','llm','','unknown','b','2025-01-01',0,0),
               (3,'done','rule','짧은 글','unknown','c','2025-01-01',0,0);
        INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)
        VALUES (1,11,'한줄단서','request','a');
        INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote,item_state)
        VALUES (1,0,'decision','예산 승인',11,'인용단서',''),
               (1,1,'action','검사 진행',11,'검사단서','unknown'),
               (1,2,'result','결과단서',11,'측정단서','');
        INSERT INTO ai_run(stage,endpoint,model,prompt_version,params,started_at,finished_at)
        VALUES ('thread_card','local','fake','1','{}','2025-01-01T00:00:00Z','2025-01-01T00:00:02Z'),
               ('thread_card','local','fake','1','{}','2025-01-01T00:01:00Z','2025-01-01T00:01:03Z'),
               ('mail_interpretation','local','fake','1','{}','2025-01-01T01:00:00Z','2025-01-01T01:00:04Z');
    """)
    payload = gold_payload()
    payload["cards"][0]["action_items"] = [item("검사 진행", "invented-mail", owner="", due="", state="done")]
    gold = scoring.Gold(tuple(payload["cards"]), {"invented-thread": "open", "missing": "resolved"})
    got = scoring.evaluate_cards(
        conn,
        gold,
        {"invented-mail": 11},
        {"invented-thread": 1, "missing": 2},
        [{"mail_ids": [11], "must_contain": ["결과단서", "한줄단서"]}],
        {"version": 1, "decision": {"invented-thread": 0}},
    )
    assert got["cards"] == {"llm": 2, "rule": 1, "failed": 1, "truncated": 1}
    assert got["format_fail_rate"] == 0.5
    assert got["quote_pass_rate"] == 0.75
    assert got["decision"] == {"precision": 0, "recall": 0, "adjusted": 1}
    assert got["action"] == {"precision": 1, "recall": 1, "state_agreement": 0}
    assert got["role_accuracy"] == 1
    assert got["state"]["unknown"] == 1
    assert got["seconds"]["thread_card"] == {"seconds": 5, "calls": 2}
    assert got["seconds"]["mail_interpretation"] == {"seconds": 4, "calls": 1}
    assert got["card_answer_coverage"] == {
        "citable": 0.5,
        "citable_without_results": 0,
        "with_guidance": 1,
        "questions": 1,
    }
    with pytest.raises(ValueError, match="adjustment_invalid"):
        scoring.evaluate_cards(
            conn,
            gold,
            {"invented-mail": 11},
            {"invented-thread": 1, "missing": 2},
            [],
            {"version": 1, "decision": {"invented-thread": 2}},
        )
    # 실패한 재생성이 옛 규칙 카드를 남긴 경우도 모델 실패율의 분모에 포함한다.
    conn.execute("UPDATE thread_card SET failed_hash='new-input' WHERE thread_id=3")
    got = scoring.evaluate_cards(conn, gold, {"invented-mail": 11}, {"invented-thread": 1, "missing": 2}, [])
    assert got["cards"] == {"llm": 3, "rule": 0, "failed": 2, "truncated": 1}
    assert got["format_fail_rate"] == 2 / 3

    # 실제 파일을 읽는 옵트인 경로도 합성 DB/정답만으로 확인한다.
    from .test_card_quality import _measure

    conn.commit()
    sample = tmp_path / "sample"
    sample.mkdir()
    (sample / "thread_cards_gold_v1.json").write_text(json.dumps(payload), encoding="utf-8")
    (sample / "messages.jsonl").write_text(
        json.dumps(
            {
                "id": "invented-mail",
                "thread_id": "invented-thread",
                "internet_message_id": "<invented>",
                "sent_at": "2025-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    qa = sample / "questions.json"
    qa.write_text(
        json.dumps(
            [
                {
                    "id": "invented-q",
                    "type": "fact",
                    "question": "합성 질문",
                    "evidence": [{"message_id": "invented-mail"}],
                    "must_contain": ["한줄단서"],
                }
            ]
        ),
        encoding="utf-8",
    )
    report = tmp_path / "numbers.json"
    monkeypatch.setenv("MAILMGR_CARD_EVAL_QA", str(qa))
    monkeypatch.setenv("MAILMGR_CARD_EVAL_RESULT", str(report))
    monkeypatch.delenv("MAILMGR_CARD_EVAL_ADJUST", raising=False)
    monkeypatch.delenv("MAILMGR_CARD_EVAL_GOLD", raising=False)
    before = (tmp_path / "data" / "mail.db").read_bytes()
    measured = _measure(tmp_path / "data", sample)
    assert json.loads(report.read_text(encoding="utf-8")) == measured
    assert measured["excluded"] == {"decision": 0, "change": 0, "action": 0, "roles": 0}
    assert measured["card_answer_coverage"]["with_guidance"] == 1
    assert (tmp_path / "data" / "mail.db").read_bytes() == before
    monkeypatch.setenv("MAILMGR_CARD_EVAL_RESULT", str(qa))
    with pytest.raises(ValueError):
        _measure(tmp_path / "data", sample)
    store.close()


def test_coverage_gives_each_eligible_question_equal_weight():
    cards = [
        {
            "summary": "",
            "mails": [{"mail_id": 1, "line": ""}],
            "items": [{"kind": "decision", "text": "가", "quote": ""}],
        }
    ]
    questions = [
        {"mail_ids": [1], "must_contain": ["가"]},
        {"mail_ids": [1], "must_contain": ["나", "다", "라"]},
    ]
    assert scoring.answer_coverage(questions, cards)["citable"] == 0.5


def test_coverage_includes_action_completion_quote_but_not_owner():
    cards = [
        {
            "summary": "",
            "mails": [{"mail_id": 1, "line": ""}],
            "items": [
                {"kind": "action", "text": "", "quote": "", "state_quote": "완료근거", "owner": "담당자"},
            ],
        }
    ]
    got = scoring.answer_coverage([{"mail_ids": [1], "must_contain": ["완료근거", "담당자"]}], cards)
    assert got["citable"] == 0.5
