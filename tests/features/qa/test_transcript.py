from dataclasses import replace
from datetime import datetime
from threading import Event

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mailmgr.core.store import Store
from mailmgr.features.qa import store
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import SearchOutcome
from mailmgr.features.qa.schema import CHAT_MIGRATIONS
from mailmgr.features.qa.transcript import Transcript

from .conftest import add_mail
from .fakes import BODY, SIGNATURES, setup, signed, tool
from .test_runner import make_runner, wait_done


def main_messages(deps, n=-1):
    return [messages for stage, messages, *_ in deps.llm.calls if stage == "qa_main"][n]


def first_deps(*, draft="일정입니다 [2]", verify=None):
    return setup(
        tool("list_mails", group_by="date"),
        signed(tool("semantic_search", query="납품 일정")),
        {"quotes": [{"source": 1, "quote": BODY}]},
        tool("submit_answer", answer=draft, not_found=[]),
        {"units": [{"n": 1, "supported": True}]} if verify is None else verify,
    )


def start(runner, cid=None, question="질문"):
    cid, tid = runner.start(cid, question)
    turn = wait_done(runner, tid)
    assert turn["status"] == "done", turn["error"]
    return cid, tid, turn


def first(qa_store, deps=None):
    add_mail(qa_store.writer, 1, body=BODY)
    runner = make_runner(qa_store, deps or first_deps())
    cid, tid, _ = start(runner)
    return runner, cid, tid


def following(runner, cid, deps=None):
    deps = deps or setup(
        tool("submit_answer", answer="앞서 찾은 일정입니다 [2]", not_found=[]),
        {"units": [{"n": 1, "supported": True}]},
    )
    runner.deps_factory = lambda _: deps
    _, _, turn = start(runner, cid, "이어 묻기")
    return deps, turn


def test_second_turn_sees_first_turn_tool_results(qa_store):
    runner, cid, _ = first(qa_store)
    try:
        deps, _ = following(runner, cid)
        assert any(isinstance(m, ToolMessage) and BODY in m.text for m in main_messages(deps, 0))
    finally:
        runner.close()


def test_second_turn_can_cite_first_turn_evidence(qa_store):
    runner, cid, _ = first(qa_store)
    try:
        _, turn = following(runner, cid)
        assert [citation["mail_id"] for citation in turn["citations"]] == [1]
        assert turn["outcome"] == "answered"
    finally:
        runner.close()


def test_transcript_survives_runner_restart(qa_store):
    runner, cid, _ = first(qa_store)
    runner.close()
    restarted = make_runner(qa_store, setup())
    try:
        deps, turn = following(restarted, cid)
        assert any(isinstance(m, ToolMessage) and BODY in m.text for m in main_messages(deps, 0))
        assert [citation["mail_id"] for citation in turn["citations"]] == [1]
    finally:
        restarted.close()


def test_saved_observed_mails_restore_in_turn_order(chat_db):
    conn = chat_db.writer
    transcript = Transcript()
    cid, tid = store.create_turn(conn, "첫 질문")
    first = Ledger()
    first.observe_mails([5, 7])
    transcript.append(conn, cid, tid, [HumanMessage("첫 질문")], [[]], ledger_state=first.dump())
    reopened = Ledger.load(Transcript().dialogue(conn, cid).ledger_state)
    assert reopened.seen_mails(50) == (7, 5)
    _, next_turn = store.create_turn(conn, "다음 질문", conversation_id=cid)
    reopened.observe_mails([9, 5])
    transcript.append(conn, cid, next_turn, [], [], ledger_state=reopened.dump())
    assert Ledger.load(transcript.dialogue(conn, cid).ledger_state).seen_mails(50) == (5, 9, 7)
    transcript.drop_turn(conn, next_turn)
    assert Ledger.load(transcript.dialogue(conn, cid).ledger_state).seen_mails(50) == (7, 5)


def test_qa_migration_keeps_old_transcript_without_observed_mails(tmp_path):
    database = Store(tmp_path)
    try:
        database.migrate([migration for migration in CHAT_MIGRATIONS if migration.version <= 5])
        conn = database.writer
        cid, _ = store.create_turn(conn, "옛 질문")
        assert database.migrate(CHAT_MIGRATIONS) == [("qa", 6), ("qa", 7)]
        dialogue = Transcript().dialogue(conn, cid)
        assert dialogue.ledger_state["observed"] == []
        assert Ledger.load(dialogue.ledger_state).seen_mails(50) == ()
    finally:
        database.close()


def test_replacement_updates_saved_observed_mails(chat_db):
    conn = chat_db.writer
    cid, tid = store.create_turn(conn, "질문")
    transcript = Transcript()
    transcript.append(conn, cid, tid, [], [], ledger_state={"observed": [7, 8, 5]})
    store.replace_mail(conn, 5, 7)
    assert Ledger.load(transcript.dialogue(conn, cid).ledger_state).seen_mails(50) == (7, 8)
    assert [row[0] for row in conn.execute("SELECT mail_id FROM qa_turn_mail ORDER BY mail_id")] == [7, 8]


def test_turn_deletion_cascades_to_saved_observed_mails(chat_db):
    conn = chat_db.writer
    cid, tid = store.create_turn(conn, "질문")
    transcript = Transcript()
    transcript.append(conn, cid, tid, [], [], ledger_state={"observed": [7, 8]})
    conn.execute("DELETE FROM qa_turn WHERE id=?", (tid,))
    assert conn.execute("SELECT COUNT(*) FROM qa_observed_mail").fetchone()[0] == 0
    assert Ledger.load(transcript.dialogue(conn, cid).ledger_state).seen_mails(50) == ()


def test_stopped_turn_dangling_tool_call_gets_placeholder(qa_store):
    entered, release = Event(), Event()

    def pause(_):
        entered.set()
        assert release.wait(5)
        return {"quotes": []}

    deps = setup(tool("semantic_search", query="일정"), pause)
    runner = make_runner(qa_store, deps)
    try:
        cid, tid = runner.start(None, "중지할 질문")
        assert entered.wait(5)
        assert runner.stop(tid)
        release.set()
        assert wait_done(runner, tid)["status"] == "stopped"
        next_deps = setup(tool("list_mails", group_by="date"), tool("submit_answer", answer="", not_found=[]))
        following(runner, cid, next_deps)
        messages = main_messages(next_deps, 0)
        ai = next(m for m in messages if isinstance(m, AIMessage) and m.tool_calls)
        pair = next(
            m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == ai.tool_calls[0]["id"]
        )
        assert pair.text == "실행이 중지되어 결과 없음"
    finally:
        release.set()
        runner.close()


def test_retry_drops_turn_messages_and_ledger_entries(qa_store, chat_db):
    from mailmgr.features.qa.transcript import Transcript

    deps = setup(
        tool("semantic_search", query="다시 시도 전 검색"),
        {"quotes": [{"source": 1, "quote": BODY}]},
        RuntimeError("synthetic"),
    )
    add_mail(qa_store.writer, 1)
    runner = make_runner(qa_store, deps)
    try:
        cid, tid = runner.start(None, "다시 시도할 질문")
        assert wait_done(runner, tid)["status"] == "failed"
        assert BODY in "\n".join(m.text for m in Transcript().load(chat_db.writer, cid))
        next_deps = setup(tool("list_mails", group_by="date"), tool("submit_answer", answer="", not_found=[]))
        runner.deps_factory = lambda _: next_deps
        assert runner.retry(tid) == (cid, tid)
        assert wait_done(runner, tid)["status"] == "done"
        assert BODY not in "\n".join(m.text for m in Transcript().load(chat_db.writer, cid))
        assert (
            chat_db.writer.execute(
                "SELECT COUNT(*) FROM qa_ledger WHERE json_extract(entry,'$.mail_id')=1"
            ).fetchone()[0]
            == 0
        )
    finally:
        runner.close()


def test_excluded_mail_content_not_sent(qa_store, chat_db):
    runner, cid, _ = first(qa_store, first_deps(draft=f"{BODY} [2]"))
    try:
        rejected = tool("submit_answer", answer="이전 자료 [2]", not_found=[])
        deps = setup(rejected, rejected, rejected, outcomes=[SearchOutcome((), False)])
        deps.read.mails.clear()
        deps, turn = following(runner, cid, deps)
        sent = "\n".join(str(m.content) + repr(getattr(m, "tool_calls", [])) for m in main_messages(deps, 0))
        assert BODY not in sent
        assert "[제외된 메일의 내용이라 생략]" in sent
        assert turn["citations"] == []
        assert any(not unit["verified"] for unit in turn["answer_units"])
        assert chat_db.writer.execute("SELECT 1 FROM qa_message WHERE instr(content,?)", (BODY,)).fetchone()
    finally:
        runner.close()


def test_submit_answer_pair_carries_verified_answer(qa_store, chat_db):
    from mailmgr.features.qa.transcript import Transcript

    deps = first_deps(
        draft="맞는 일정 [2]\n\n잘못된 일정 [2]",
        verify={"units": [{"n": 1, "supported": True}, {"n": 2, "supported": False}]},
    )
    runner, cid, _ = first(qa_store, deps)
    try:
        messages = Transcript().load(chat_db.writer, cid)
        submit = next(
            c
            for m in messages
            if isinstance(m, AIMessage)
            for c in m.tool_calls
            if c["name"] == "submit_answer"
        )
        pair = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == submit["id"])
        assert "답변을 제출했습니다. 사용자에게 보인 답변:" in pair.text
        assert "맞는 일정 [2]" in pair.text and "뺀 문장 1개" in pair.text
    finally:
        runner.close()


def test_legacy_conversation_bootstraps_from_history_and_continues_numbers(qa_store, chat_db):
    add_mail(qa_store.writer, 1)
    cid, tid = store.create_turn(chat_db.writer, "옛 질문")
    chat_db.writer.execute(
        "UPDATE qa_turn SET status='done', answer_md='옛 답 [8](#cite-8)' WHERE id=?", (tid,)
    )
    chat_db.writer.execute(
        "INSERT INTO qa_citation(turn_id,number,kind,mail_id) VALUES (?,8,'mail',1)", (tid,)
    )
    chat_db.writer.execute("UPDATE qa_conversation SET summary=? WHERE id=?", ("옛 요약", cid))
    deps = setup(tool("list_mails", group_by="date"), tool("submit_answer", answer="", not_found=[]))
    runner = make_runner(qa_store, deps)
    try:
        _, _, turn = start(runner, cid)
        messages = main_messages(deps, 0)
        assert any(
            "이전 대화(도구 기록 없음)" in m.text and "옛 요약" in m.text and "옛 답 [8]" in m.text
            for m in messages
        )
        assert [entry["n"] for entry in turn["process"]["ledger"]] == [9]
    finally:
        runner.close()


def test_image_blocks_stored_as_text_marker(chat_db):
    from mailmgr.features.qa.transcript import Transcript

    cid, tid = store.create_turn(chat_db.writer, "질문")
    transcript = Transcript()
    message = ToolMessage(
        [
            {"type": "text", "text": "이미지 설명"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,yAAA"},
                "number": 3,
                "description": "그래프",
            },
        ],
        tool_call_id="call",
    )
    transcript.append(chat_db.writer, cid, tid, [message], [[1]])
    [saved] = transcript.load(chat_db.writer, cid)
    assert "[이미지 근거 3 · 그래프]" in saved.text
    assert "yAAA" not in str(saved.content)


def test_profile_in_system_prompt_only(qa_store, chat_db):
    from mailmgr.features.qa.transcript import Transcript

    deps = first_deps()
    deps.read.owner = replace(deps.read.owner, work="합성 모터 업무")
    runner, cid, _ = first(qa_store, deps)
    try:
        assert "내 주요 업무: 합성 모터 업무" in main_messages(deps, 0)[0].text
        assert main_messages(deps, 0)[0].type == "system"
        assert all("합성 모터 업무" not in m.text for m in Transcript().load(chat_db.writer, cid))
    finally:
        runner.close()


def test_date_only_on_first_question_without_time(qa_store):
    runner = make_runner(qa_store, setup())
    cid = None
    try:
        for day, show in [(1, True), (1, False), (2, True), (2, False)]:
            deps = setup(tool("list_mails", group_by="date"), tool("submit_answer", answer="", not_found=[]))
            deps = replace(deps, now=lambda day=day: datetime(2026, 12, day, 8, 23).astimezone())
            runner.deps_factory = lambda _, deps=deps: deps
            cid, _, _ = start(runner, cid)
            question = main_messages(deps, 0)[-1].text
            assert question == (f"오늘: 2026-12-{day:02}\n" if show else "") + "새 질문: 질문"
    finally:
        runner.close()


def test_switching_tool_mode_rewrites_sent_copy(qa_store, chat_db):
    from mailmgr.features.qa.transcript import Transcript

    runner, cid, _ = first(qa_store)
    try:
        deps = setup(
            tool("submit_answer", answer="앞서 찾은 일정입니다 [2]", not_found=[]),
            {"units": [{"n": 1, "supported": True}]},
        )
        deps.llm.tool_mode = "json"
        following(runner, cid, deps)
        sent = main_messages(deps, 0)
        assert not any(SIGNATURES in m.additional_kwargs for m in sent)
        assert any('"tool": "semantic_search"' in m.text for m in sent)
        assert any(SIGNATURES in m.additional_kwargs for m in Transcript().load(chat_db.writer, cid))
    finally:
        runner.close()


def test_unverified_sentences_kept_in_order_and_marked(qa_store, chat_db):
    from mailmgr.features.qa.transcript import Transcript

    deps = first_deps(
        draft="첫 사실 [2]\n\n가운데 주장 [2]\n\n끝 사실 [2]",
        verify={
            "units": [{"n": 1, "supported": True}, {"n": 2, "supported": False}, {"n": 3, "supported": True}]
        },
    )
    runner, cid, tid = first(qa_store, deps)
    try:
        units = store.get_turn(chat_db.writer, tid)["answer_units"]
        assert [unit["text"] for unit in units] == ["첫 사실", "가운데 주장", "끝 사실"]
        assert [unit["verified"] for unit in units] == [True, False, True]
        assert units[1]["citations"] == []
        assert any(
            "가운데 주장 (근거 확인 안 됨)" in m.text
            for m in Transcript().load(chat_db.writer, cid)
            if isinstance(m, ToolMessage)
        )
    finally:
        runner.close()
