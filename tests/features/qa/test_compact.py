import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.ports import MainContext
from mailmgr.features.qa.skills import Skill
from mailmgr.features.qa.transcript import Transcript

from .fakes import FakeLlm, setup, tool
from .test_runner import make_runner, wait_done

EMPTY = tool("submit_answer", answer="", not_found=[])
OLD = "오래된 기록 " * 18000


def summary(text="정리됨 [4], 메일 42"):
    return LlmResult(text, 1, "fake", "fake")


def seed(chat_db, text=OLD):
    from mailmgr.features.qa import store

    with chat_db.batch() as conn:
        cid, tid = store.create_turn(conn, "지난 대화")
        Transcript().append(conn, cid, tid, [HumanMessage(text)], [[]])
        conn.execute("UPDATE qa_turn SET status='done' WHERE id=?", (tid,))
    return cid


def tool_result(text):
    return [
        AIMessage("", tool_calls=[dict(name="list_mails", args={}, id="t")]),
        ToolMessage(text, tool_call_id="t"),
    ]


def test_estimate_and_threshold_values():
    from mailmgr.features.qa.compact import Measurement, estimate, measure, threshold

    context = MainContext(10000, 65536, 20000)
    assert estimate(context, 2000, 0.5) == 11000
    assert estimate(None, 2000, None) == 1000
    assert threshold(65536, 8192, 100) == 57344
    assert threshold(65536, 8192, 50) == 28672
    measured = Measurement(MainContext(20000, 65536, 20000), 15000, "first", overhead_chars=5000)
    assert measure("first", measured, 15000, 5000) == (20000, False, 1.0)
    assert measure("second", measured, 15000, 5000) == (10000, True, None)


def test_auto_compact_before_main_call_when_over_threshold(qa_store, chat_db):
    cid = seed(chat_db)
    deps = setup(summary(), EMPTY, context_limit=65536, input_chars=200000)
    runner = make_runner(qa_store, deps)
    try:
        _, tid = runner.start(cid, "이어 묻기")
        assert wait_done(runner, tid)["status"] == "done"
        assert [stage for stage, *_ in deps.llm.calls][:2] == ["qa_compact", "qa_main"]
        saved = Transcript().load(chat_db.writer, cid)
        assert saved[0].text.startswith("오늘: ") and "[4]" in saved[0].text
        assert all(OLD not in m.text for m in saved)
        assert chat_db.writer.execute("SELECT COUNT(*) FROM qa_compaction").fetchone()[0] == 1
    finally:
        runner.close()


def test_mid_turn_compaction_repeats_question():
    deps = setup(tool("read_skill", name="large"), summary(), tool("list_mails"), EMPTY, context_limit=10000)
    deps.llm.limit = 200000
    from dataclasses import replace

    deps = replace(deps, skills=(Skill("large", "설명", "직접 확인 " * 12000),))
    run("이번 질문", deps=deps, auto_compact_pct=85)
    assert [s for s, *_ in deps.llm.calls][:3] == ["qa_main", "qa_compact", "qa_main"]
    messages = deps.llm.calls[2][1]
    assert messages[-1].text == "새 질문: 이번 질문"


def test_compaction_capped_at_five_then_context_full():
    from mailmgr.features.qa.compact import ContextFull

    deps = setup(*(summary(OLD) for _ in range(5)), context_limit=65536, input_chars=200000)
    with pytest.raises(ContextFull):
        run("질문", deps=deps, transcript=[HumanMessage(OLD)])
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_compact"] * 5


def test_provider_overflow_triggers_one_compaction_and_retry():
    from mailmgr.core.llm.gateway import ContextOverflow

    deps = setup(ContextOverflow("fake overflow"), summary(), EMPTY, context_limit=65536)
    run("질문", deps=deps, transcript=[HumanMessage("이전 기록")])
    assert [stage for stage, *_ in deps.llm.calls][:3] == ["qa_main", "qa_compact", "qa_main"]


def test_summary_failure_falls_back_with_notice():
    deps = setup(RuntimeError("요약 실패"), EMPTY, context_limit=65536, input_chars=200000)
    events = []
    run("질문", deps=deps, event=events.append, transcript=tool_result(OLD))
    assert any(event.get("code") == "compact_failed" for event in events)
    assert all(OLD not in m.text for m in deps.llm.calls[1][1])


def test_auto_compact_off_never_compacts():
    deps = setup(EMPTY, context_limit=65536, input_chars=200000)
    run("질문", deps=deps, auto_compact=False, transcript=tool_result(OLD))
    assert deps.llm.calls[0][0] == "qa_main"
    assert all(OLD not in m.text for m in deps.llm.calls[0][1])


def test_summary_bounded_by_compact_max_tokens(qa_store):
    from dataclasses import replace

    from mailmgr.app.qa_llm import QaLlm
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore, load_stage, save_stage
    from mailmgr.features.qa.compact import summarize

    output = "x" * 2500
    seen = []
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    def chat_factory(endpoint, stage, key):
        seen.append(stage.max_tokens)
        return FakeListChatModel(responses=[output])

    save_stage(qa_store.config, replace(load_stage(qa_store.config, "qa_compact"), max_tokens=321))
    llm = QaLlm(
        qa_store,
        LlmGateway(
            MemoryCredentialStore(),
            qa_store.data_dir / "logs",
            chat_factory=chat_factory,
            config=qa_store.config,
        ),
    )
    assert summarize([HumanMessage("질문")], llm=llm, budget=Budget(), check_cancel=lambda: None) == output
    assert seen and set(seen) == {321}


def test_skill_body_once_after_two_compactions():
    from mailmgr.features.qa.compact import compact_messages

    line = "스킬에만 있는 고정 지시문"
    messages = [
        AIMessage("", tool_calls=[dict(name="read_skill", args={"name": "one"}, id="s")]),
        ToolMessage(line, tool_call_id="s"),
    ]
    for _ in range(2):
        llm = FakeLlm(summary(f"요약\n{line}"))
        record, messages = compact_messages(
            messages,
            llm=llm,
            budget=Budget(),
            check_cancel=lambda: None,
            today="2026-12-01",
            skills=(Skill("one", "설명", line),),
            names=("one",),
        )
        sent = llm.calls[0][1][0].text
        assert line not in sent and "[고정 정보: 스킬 one — 압축 뒤 다시 넣음]" in sent
        assert sum(m.text.count(line) for m in messages) == 1
        assert record == "요약"


def test_skill_reinject_limits():
    from mailmgr.features.qa.skills import reinject

    skills = (Skill("large", "", "A" * 12000), *(Skill(f"s{i}", "", str(i) * 6000) for i in range(9)))
    messages = reinject(skills, ("large", *(f"s{i}" for i in range(9))), ratio=0.5)
    assert len(messages) == 10
    assert "8" * 6000 in messages[0].text
    assert "0" * 6000 not in messages[-2].text
    assert "A" * 12000 not in messages[-1].text


def test_trim_not_before_auto_compact():
    content = "Z" * 40000
    deps = setup(EMPTY, context_limit=65536, input_chars=38000)
    run("질문", deps=deps, transcript=tool_result(content))
    assert deps.llm.calls[0][0] == "qa_main"
    assert any(content in message.text for message in deps.llm.calls[0][1])
