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
    # 문맥 한도는 메인 모델 요약(A)이 창 안에 드는 값이어야 한다. 시스템 프롬프트가 길어지면 경계를 넘는다.
    deps = setup(tool("read_skill", name="large"), summary(), tool("list_mails"), EMPTY, context_limit=10500)
    deps.llm.limit = 200000
    from dataclasses import replace

    deps = replace(deps, skills=(Skill("large", "설명", "직접 확인 " * 12000),))
    run("이번 질문", deps=deps, auto_compact_pct=85)
    # 턴 중간 압축도 메인 모델 요약(A)을 먼저 쓴다. 둘째 호출이 출력 상한을 덮어쓴 요약 호출이다.
    assert [s for s, *_ in deps.llm.calls][:3] == ["qa_main", "qa_main", "qa_main"]
    # 요약 호출의 출력 상한은 qa_main 출력 최대 토큰(기본 2048, 생각 토큰 자리 포함)이다.
    assert deps.llm.output_limits[:3] == [None, 2048, None]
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
    # 짧은 대화라 메인 모델 요약(A)이 들어간다(창 − 여유 안).
    assert [stage for stage, *_ in deps.llm.calls][:3] == ["qa_main", "qa_main", "qa_main"]
    assert deps.llm.output_limits[1] == 2048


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
        result = compact_messages(
            messages,
            llm=llm,
            budget=Budget(),
            check_cancel=lambda: None,
            today="2026-12-01",
            skills=(Skill("one", "설명", line),),
            names=("one",),
        )
        # native 요청이 없으면 글 방식(B)이다. 스킬 본문은 요약 입력에서 고정 정보 표지로 바뀐다.
        assert (result.method, result.reason) == ("text", None)
        sent = llm.calls[0][1][0].text
        assert line not in sent and "[고정 정보: 스킬 one — 압축 뒤 다시 넣음]" in sent
        messages = result.messages
        assert sum(m.text.count(line) for m in messages) == 1
        assert result.summary == "요약"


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


# --- Claude Code 방식 압축(A)과 글 방식 대비책(B) ---
STYLE_PROMPT = "지금까지의 대화를 요약하라. 도구를 부르지 말고 요약 글만 답한다."


def measured(tokens, response):
    """첫 메인 호출이 문맥 tokens를 쓴 것으로 측정되게 한다. 다음 호출 전 추정이 압축 한계를 넘는다."""

    def reply(_):
        from mailmgr.features.qa import ports

        sink = ports.usage_sink.get()
        assert sink is not None
        sink.append(ports.AttemptUsage(ports.TokenUsage(tokens, 0, 5), 100000))
        return response

    return reply


def native_run(*responses, tokens=98000):
    """창 100,000토큰, 앞선 대화 120,000자. 첫 메인 호출의 측정값이 압축 한계(97,952) 근처가 되게 한다.

    tokens=98,000이면 도구 결과 뒤 추정(약 98,150)이 한계를 넘고,
    요약 지시·출력 상한을 더해도 창 − 여유 안이다(A).
    99,500이면 창 − 여유(99,744)를 넘는다(B, too_large).
    """
    from mailmgr.features.qa.compact import NativeStyle

    deps = setup(measured(tokens, tool("list_mails")), *responses, context_limit=100000, input_chars=400000)
    events, records = [], []
    run(
        "몇 통?",
        deps=deps,
        event=events.append,
        on_compaction=lambda record, _: records.append(record),
        native_compact=NativeStyle(STYLE_PROMPT, 1000, 300),
        transcript=[HumanMessage("이전 기록 " * 20000)],
    )
    return deps, events, records


def stages(deps):
    """답 점검(qa_coverage)은 압축과 무관하므로 뺀다."""
    return [stage for stage, *_ in deps.llm.calls if stage != "qa_coverage"]


def test_native_compaction_reuses_main_prefix():
    deps, events, records = native_run(summary("요약됨 [1]"), EMPTY)
    calls = deps.llm.calls
    assert stages(deps) == ["qa_main", "qa_main", "qa_main"]
    first, compact = calls[0], calls[1]
    # 시스템 메시지·도구 정의·메시지 앞부분이 직전 메인 호출과 같고, 끝에 요약 지시 하나만 붙는다.
    assert compact[1][: len(first[1])] == first[1]
    assert compact[2] == first[2]
    assert isinstance(compact[1][-1], HumanMessage) and compact[1][-1].text.startswith(STYLE_PROMPT)
    assert sum(isinstance(m, HumanMessage) and STYLE_PROMPT in m.text for m in compact[1]) == 1
    # 호출의 출력 상한은 qa_main 값(1000), 요약 글 상한(300)은 지시에 적는다.
    assert deps.llm.output_limits[:3] == [None, 1000, None]
    assert "요약 글은 300토큰" in compact[1][-1].text
    assert [(r.method, r.reason, r.summary) for r in records] == [("native", None, "요약됨 [1]")]
    end = next(e for e in events if e["type"] == "compact_end")
    assert (end["status"], end["method"]) == ("done", "native")
    # 요약 호출은 메인 문맥 측정(context 사건)에 쓰지 않는다.
    assert len([e for e in events if e["type"] == "context" and not e["estimated"]]) == 1
    assert "요약됨 [1]" in calls[2][1][1].text


def test_native_compaction_tool_call_retries_then_falls_back():
    deps, events, records = native_run(tool("list_mails"), tool("count_mails"), summary("글 요약"), EMPTY)
    assert stages(deps) == ["qa_main", "qa_main", "qa_main", "qa_compact", "qa_main"]
    retry = deps.llm.calls[2][1][-1].text
    assert retry.startswith(STYLE_PROMPT) and retry != deps.llm.calls[1][1][-1].text
    assert deps.llm.calls[2][1][:-1] == deps.llm.calls[1][1][:-1]
    assert [(r.method, r.reason) for r in records] == [("text", "tool_call")]
    end = next(e for e in events if e["type"] == "compact_end")
    assert end["method"] == "text"


def test_native_compaction_too_large_uses_text():
    deps, _, records = native_run(summary("글 요약"), EMPTY, tokens=99500)
    assert stages(deps) == ["qa_main", "qa_compact", "qa_main"]
    assert [(r.method, r.reason) for r in records] == [("text", "too_large")]


def test_native_compaction_overflow_falls_back():
    from mailmgr.core.llm.gateway import ContextOverflow

    deps, _, records = native_run(ContextOverflow("fake overflow"), summary("글 요약"), EMPTY)
    assert stages(deps) == ["qa_main", "qa_main", "qa_compact", "qa_main"]
    assert [(r.method, r.reason) for r in records] == [("text", "overflow")]


def test_native_summary_strips_skill_lines():
    from langchain_core.messages import SystemMessage

    from mailmgr.features.qa.compact import NativeRequest, NativeStyle, compact_messages

    line = "스킬에만 있는 고정 지시문"
    messages = [
        AIMessage("", tool_calls=[dict(name="read_skill", args={"name": "one"}, id="s")]),
        ToolMessage(line, tool_call_id="s"),
    ]
    prefix = [SystemMessage("프로필"), *messages]
    llm = FakeLlm(summary(f"요약\n{line}\n남은 일 없음"))
    result = compact_messages(
        messages,
        llm=llm,
        budget=Budget(),
        check_cancel=lambda: None,
        today="2026-12-01",
        skills=(Skill("one", "설명", line),),
        names=("one",),
        native=NativeRequest(prefix, (), NativeStyle(STYLE_PROMPT, 1000, 300), fits=True),
    )
    assert (result.method, result.reason) == ("native", None)
    assert result.summary == "요약\n남은 일 없음"
    # 캐시를 위해 보낸 사본은 바꾸지 않는다(스킬 본문도 그대로).
    assert llm.calls[0][1][:-1] == prefix
    assert llm.calls[0][1][-1].text == f"{STYLE_PROMPT}\n\n요약 글은 300토큰(약 600자) 안으로 쓴다."
    # 기본 요약 지시(사용자 편집 가능한 프롬프트 파일)는 스킬 본문을 요약에 쓰지 말라고 적는다.
    from mailmgr.core.llm.defaults import package_prompt

    default = package_prompt("qa_main.compact")
    assert "스킬 본문은 압축 뒤" in default and "submit_answer" in default
    assert sum(m.text.count(line) for m in result.messages) == 1


def native_compact(*responses):
    """대화 두 메시지를 요약 지시 하나로 A 요약한다. 분량 상한 300토큰(기본 비율로 약 600자)."""
    from langchain_core.messages import SystemMessage

    from mailmgr.features.qa.compact import NativeRequest, NativeStyle, compact_messages

    messages = [HumanMessage("이전 질문"), AIMessage("이전 답")]
    llm = FakeLlm(*responses)
    result = compact_messages(
        messages,
        llm=llm,
        budget=Budget(),
        check_cancel=lambda: None,
        today="2026-12-01",
        skills=(),
        names=(),
        native=NativeRequest(
            [SystemMessage("프로필"), *messages], (), NativeStyle(STYLE_PROMPT, 1000, 300), True
        ),
    )
    return llm, result


def test_native_summary_over_limit_retries_once_then_clips_at_line():
    long = "\n".join(f"{n}번째 줄 요약 내용" for n in range(100))
    llm, result = native_compact(summary(long), summary(long + "\n더 긴 줄"))
    assert [stage for stage, *_ in llm.calls] == ["qa_main", "qa_main"]
    retry = llm.calls[1][1][-1].text
    assert "상한을 넘었다" in retry and "300토큰(약 600자)" in retry
    assert (result.method, result.reason, result.truncated) == ("native", None, True)
    assert len(result.summary) <= 600 and long.startswith(result.summary)
    assert result.summary.endswith("요약 내용")


def test_native_summary_shortened_on_retry_is_not_truncated():
    long = "가" * 700
    llm, result = native_compact(summary(long), summary("줄인 요약"))
    assert (result.summary, result.truncated, len(llm.calls)) == ("줄인 요약", False, 2)


def test_native_cut_by_output_limit_falls_back_with_length_reason():
    from mailmgr.core.llm import LlmResult

    cut = LlmResult("", 1, "fake", "fake", status="failed", cut=True)
    llm, result = native_compact(cut, cut, summary("글 요약"))
    assert [stage for stage, *_ in llm.calls] == ["qa_main", "qa_main", "qa_compact"]
    assert (result.method, result.reason, result.summary) == ("text", "length", "글 요약")


def test_compaction_record_keeps_length_reason_and_truncated(chat_db):
    from mailmgr.features.qa import store
    from mailmgr.features.qa.compact import Compaction

    cid = seed(chat_db)
    with chat_db.batch() as conn:
        for record in (
            Compaction("auto", "", "요약", 9000, 900, "text", "length"),
            Compaction("auto", "", "요약", 9000, 900, "native", None, True),
        ):
            store.record_compaction(conn, cid, None, record)
    rows = chat_db.writer.execute("SELECT method,reason,truncated FROM qa_compaction ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("text", "length", 0), ("native", None, 1)]
