"""질문 API 계약과 서버 수명. 모델·검색 호출은 합성 실행으로 대체한다."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from features.qa.fakes import FakeSearch
from mailmgr.app import server
from mailmgr.app.assembly import open_chat_store, open_eval_store, open_store
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.qa_read import QaReader
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.events import MAIL_PURGED, publish
from mailmgr.core.llm import load_stage, save_stage
from mailmgr.core.llm.config import list_stages
from mailmgr.core.store import Store
from mailmgr.features.qa import runner as execution
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.domain.answer import Answer, Citation, Excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.events import EventBuffer
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import Deps, MainContext, TokenUsage
from mailmgr.features.qa.settings import ToolChoice

AGENT_STAGES = {
    "qa_main",
    "qa_semantic_search",
    "qa_explore",
    "qa_verify",
    "qa_inquiry",
    "qa_compact",
    "qa_coverage",
    "qa_route",
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    state = SimpleNamespace(
        entered=Event(),
        release=Event(),
        error=None,
        activity=[],
        runners=[],
        used=TokenUsage(),
        ledger_ids=[],
        activity_ids=[],
        draft_text=None,
    )
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(BuildWorker, "activity", lambda self: state.activity.append(1))
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)

    def run(*args, **kwargs):
        ledger = Ledger()
        for mid in state.ledger_ids:
            ledger.add_meta(mid, {})
        kwargs["observe_ledger"](ledger)
        if state.activity_ids:
            kwargs["deps"].observe_activity_mails(state.activity_ids)
            kwargs["event"](dict(type="subagent_text", parent_id="explore", text="subagent_private"))
        if getattr(state, "fragments", None):
            # 긴 턴: 끝난 호출의 조각이 화면이 커서를 잡은 뒤 상한에 닿아 합쳐진다(2026-12-14).
            emit = kwargs["event"]
            emit(dict(type="model_start", stage="qa_main", call=1))
            half = len(state.fragments) // 2
            for text in state.fragments[:half]:
                emit(dict(type="thinking_delta", call=1, attempt=1, text=text))
            state.mid.set()
            assert state.go.wait(10)
            for text in state.fragments[half:]:
                emit(dict(type="thinking_delta", call=1, attempt=1, text=text))
            emit(dict(type="model_end", stage="qa_main", call=1, status="done"))
            for _ in range(state.filler):
                emit(dict(type="subagent_text", text="채움"))
        if state.draft_text:
            kwargs["event"](dict(type="draft_delta", attempt=1, text=state.draft_text))
            kwargs["event"](dict(type="draft", attempt=1, text=state.draft_text, outcome="coverage"))
            kwargs["event"](
                dict(type="verify", kept=0, removed=[dict(text=state.draft_text, reason="unsupported")])
            )
        kwargs["progress"]("verify")
        if getattr(state, "context", None) is not None:
            from mailmgr.features.qa.compact import Measurement, message_chars

            kwargs["observe_context"](state.context)
            kwargs["observe_measurement"](
                Measurement(state.context, sum(map(message_chars, kwargs["transcript"])), "")
            )
        # 한 노드 안의 서브 에이전트 호출처럼 진행 단계가 바뀌지 않아도 토큰은 늘어난다.
        state.used += TokenUsage(1200, 500, 30)
        state.entered.set()
        assert state.release.wait(10)
        state.used += TokenUsage(10, 0, 5)
        if state.error:
            raise state.error
        return RunResult(Answer("근거 없음", (), (), "unknown", 0), Ledger(), {}, 1, 1, 0)

    monkeypatch.setattr(execution, "run", run)

    def build(settings, runtime, *, config=None, activity=lambda: None):
        def deps(store):
            conn = store.reader()
            store.on_close(conn.close)
            read = QaReader(conn, store.data_dir, store.config)
            return Deps(
                read=read,
                search=FakeSearch(read, outcomes=[]),
                llm=getattr(state, "llm", SimpleNamespace(usage=lambda: state.used)),
                now=lambda: datetime.now().astimezone(),
                skills=(),
                tools=ToolChoice(),
            )

        runner = execution.QaRunner(settings.data_dir, deps, config=config, activity=activity)
        state.runners.append(runner)
        return runner

    monkeypatch.setattr(server, "build_runner", build, raising=False)

    @contextmanager
    def connect():
        app = server.create_app(settings)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            yield client, app

    state.connect, state.settings = connect, settings
    yield state
    state.release.set()
    for runner in state.runners:
        runner.close()


def wait_idle(runner):
    deadline = time.monotonic() + 3
    while runner.busy() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not runner.busy()


def timeout_turn(runner, turn_id):
    running = runner._turn_request(turn_id)
    assert running is not None
    runner._timeout(running)


def test_context_endpoint_breakdown_sums_to_measured(api):
    from features.qa.test_compact import seed

    with (
        api.connect() as (client, _),
        closing(open_chat_store(api.settings.data_dir, api.settings.config_dir)) as chat,
    ):
        cid = seed(chat, "이전 대화")
        api.context = MainContext(14000, 65536, 28000)
        api.release.set()
        ask(client, conversation_id=cid)
        wait_idle(api.runners[0])
        response = client.get(f"/api/qa/conversations/{cid}/context")
        assert response.status_code == 200
        data = response.json()
        assert data["tokens"] == 14000 and not data["estimated"]
        assert {item["key"] for item in data["breakdown"]} == {
            "system",
            "tools",
            "summary",
            "messages",
            "tool_results",
            "reserve",
            "free",
        }
        assert (
            sum(item["tokens"] for item in data["breakdown"] if item["key"] not in {"reserve", "free"})
            == 14000
        )


def test_manual_compact_conflict_and_too_small(api):
    from features.qa.test_compact import seed

    with (
        api.connect() as (client, _),
        closing(open_chat_store(api.settings.data_dir, api.settings.config_dir)) as chat,
    ):
        cid = seed(chat, "")
        path = f"/api/qa/conversations/{cid}/compact"
        response = client.post(path, json={})
        assert (response.status_code, response.json()["detail"]) == (400, "too_small")
        ask(client, conversation_id=cid)
        assert api.entered.wait(3)
        assert client.post(path, json={}).status_code == 409
        api.release.set()


def test_manual_compact_passes_instructions(api):
    from features.qa.fakes import FakeLlm
    from features.qa.test_compact import seed, summary

    api.llm = FakeLlm(summary(), context_limit=65536)
    with (
        api.connect() as (client, _),
        closing(open_chat_store(api.settings.data_dir, api.settings.config_dir)) as chat,
    ):
        cid = seed(chat, "이전 진행 사항 " * 800)
        path = f"/api/qa/conversations/{cid}"
        assert client.post(path + "/compact", json={"instructions": "x" * 501}).status_code == 422
        started = client.post(path + "/compact", json={"instructions": "납기 위주"})
        assert started.status_code == 202
        wait_idle(api.runners[0])
        events = client.get(started.json()["events"]).text
        assert '"type":"compact_start"' in events and '"type":"compact_end"' in events
        # 수동 압축도 메인 모델 요약(A): 대화 사본 끝의 요약 지시에 사용자 요청이 붙는다.
        stage, messages, *_ = api.llm.calls[0]
        assert stage == "qa_main" and api.llm.output_limits[0] is not None
        assert messages[-1].text.endswith("사용자 요청: 납기 위주")
        assert '"method":"native"' in events
        (record,) = client.get(path).json()["compactions"]
        assert record["trigger"] == "manual" and record["instructions"] == "납기 위주"
        assert (record["method"], record["reason"]) == ("native", None)


def test_api_evaluation_releases_qa_models_but_keeps_search_runtime(api, monkeypatch):
    from mailmgr.app import assembly
    from mailmgr.features.qa import evaluation

    events = []
    original = evaluation.evaluate

    def evaluate(*args, **kwargs):
        events.append("evaluate")
        assert "before_judge" in kwargs
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluation, "evaluate", evaluate)
    monkeypatch.setattr(server, "build_judge", lambda *a: None)
    monkeypatch.setattr(assembly, "release_model", lambda conn, stage, config: events.append(stage))
    monkeypatch.setattr("mailmgr.features.interpretation.adapters.ollama.is_off", lambda url: False)
    with api.connect() as (client, _app):
        monkeypatch.setattr(SearchRuntime, "close", lambda self: pytest.fail("서버 검색 런타임을 닫음"))
        source = open_eval_store(api.settings.data_dir, api.settings.config_dir)
        try:
            with source.batch() as conn:
                conn.execute(
                    "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
                    " VALUES ('q','합성 평가 질문','[]','unresolved','user')"
                )
        finally:
            source.close()
        api.release.set()
        assert client.post("/api/qa/eval", json={}).status_code == 200
        deadline = time.monotonic() + 3
        status = client.get("/api/qa/eval").json()
        while status["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.005)
            status = client.get("/api/qa/eval").json()
        assert status["status"] == "done"
        assert events[0] == "evaluate" and set(events[1:]) == AGENT_STAGES | {"qa_image"}
        monkeypatch.undo()


def ask(client, **changes):
    response = client.post("/api/qa/ask", json={"question": "질문", **changes})
    assert response.status_code == 200, response.text
    return response.json()


def test_ask_creates_conversation_and_turn(api):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        conversation = client.get(f"/api/qa/conversations/{ids['conversation_id']}").json()
        assert conversation["title"] == "질문"
        assert conversation["turns"][0]["id"] == ids["turn_id"]
        api.release.set()
        wait_idle(app.state.qa_runner)
        followup = ask(client, conversation_id=ids["conversation_id"], question="이어서")
        assert followup["conversation_id"] == ids["conversation_id"]
        wait_idle(app.state.qa_runner)
        assert len(client.get(f"/api/qa/conversations/{ids['conversation_id']}").json()["turns"]) == 2


def test_same_conversation_second_turn_conflicts(api):
    from features.qa.test_compact import seed
    from features.qa.test_runner import remote_stages

    with api.connect() as (client, app):
        remote_stages(app.state.store.config)
        first = ask(client)
        assert api.entered.wait(3)
        second = ask(client, question="독립 질문")
        assert first["conversation_id"] != second["conversation_id"]
        cid = first["conversation_id"]
        retry = client.post("/api/qa/ask", json={"question": "중복 질문", "conversation_id": cid})
        assert retry.status_code == 409
        assert client.post(f"/api/qa/conversations/{cid}/compact", json={}).status_code == 409
        assert client.get(f"/api/qa/turns/{first['turn_id']}").status_code == 200
        assert not api.activity
        assert client.put("/api/qa/settings/limits", json={"max_concurrent": 2}).status_code == 200
        with closing(open_chat_store(api.settings.data_dir, api.settings.config_dir)) as chat:
            waiting = seed(chat, "이전 내용 " * 1800)
        path = f"/api/qa/conversations/{waiting}/compact"
        compact = client.post(path, json={})
        assert compact.status_code == 202
        assert app.state.qa_runner.compaction_status(waiting)["stage"] == "queued"
        assert (
            client.post("/api/qa/ask", json={"question": "중복", "conversation_id": waiting}).status_code
            == 409
        )
        assert client.post(path + "/stop").json() == {"stopped": True}
        events = client.get(compact.json()["events"]).text
        assert '"node":"queued"' in events and '"status":"stopped"' in events
        api.release.set()


def test_ask_in_another_conversation_queues_while_local_is_running(api):
    with api.connect() as (client, _):
        ask(client)
        assert api.entered.wait(3)
        second = ask(client, question="두 번째")
        path = f"/api/qa/turns/{second['turn_id']}"
        queued = client.get(path).json()
        assert (queued["status"], queued["stage"]) == ("running", "queued")
        assert client.post(path + "/stop").json()["status"] == "stopped"
        assert client.get(path).json()["status"] == "stopped"
        assert len(client.get("/api/qa/conversations").json()["items"]) == 2
        api.release.set()


@pytest.mark.parametrize("question", ["", "  \n", "비밀" * 1001])
def test_question_length_422_with_field(api, question):
    with api.connect() as (client, _):
        response = client.post("/api/qa/ask", json={"question": question})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"][-1] == "question"
        assert "비밀" not in response.text
        assert client.get("/api/qa/conversations").json() == {"items": []}


def seed_answer(api, process=None):
    store = open_store(api.settings.data_dir, api.settings.config_dir)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,subject,is_restored,created_at) VALUES(1,'합성 제목',1,'now')")
        conn.execute("INSERT INTO triage_override VALUES(1,'indexed','now')")
    with closing(open_chat_store(store.data_dir, store.config.config_dir)) as chat, chat.batch() as conn:
        cid, tid = persistence.create_turn(conn, "저장한 질문")
        answer = Answer(
            "문장입니다. [1] 총 1통입니다. [2]",
            (
                Citation(1, "mail", 1, excerpts=(Excerpt(0, "문장", "문장", "mail", "body", None, None),)),
                Citation(
                    2,
                    "query",
                    query={
                        "tool": "count_mails",
                        "label": "전체",
                        "count": 1,
                        "mailbox_filter": {"state": "indexed"},
                    },
                    mail_ids=(1,),
                ),
            ),
            (1,),
            "answered",
            0,
        )
        assert persistence.finish_turn(
            conn,
            tid,
            answer,
            mail_exists=lambda mid: (
                store.writer.execute("SELECT 1 FROM mail WHERE id=?", (mid,)).fetchone() is not None
            ),
            process=process or {"steps": [{"tool": "semantic_search", "forced": True}]},
        )
    store.close()
    return cid, tid


def test_turn_running_then_done_payload(api):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        turn = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        assert turn["status"] == "running" and turn["stage"] == "verify" and turn["elapsed_s"] >= 0
        assert turn["answer_md"] is None and turn["citations"] == []
        assert turn["tokens"] == {"input": 1200, "cached_input": 500, "output": 30}
        api.release.set()
        wait_idle(app.state.qa_runner)
        done = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        assert done["status"] == "done"
        assert done["tokens"] == {"input": 1210, "cached_input": 500, "output": 35}
        listed = client.get(f"/api/qa/conversations/{ids['conversation_id']}").json()["turns"][0]
        assert listed["tokens"] == done["tokens"]
        cid, tid = seed_answer(api)
        turn = client.get(f"/api/qa/turns/{tid}").json()
        assert turn["process"]["steps"] == [{"tool": "semantic_search", "forced": True}]
        mail, query = turn["citations"]
        assert set(mail) == {"number", "kind", "mail", "excerpts", "query"}
        assert mail["mail"]["mail_id"] == 1 and not mail["mail"]["gone"]
        assert mail["excerpts"][0] == dict(
            seq=0,
            text="문장",
            fallback="문장",
            owner_kind="mail",
            part="body",
            attachment_id=None,
            blob_hash=None,
        )
        assert query["query"]["tool"] == "count_mails"
        assert query["query"]["count"] == 1 and query["query"]["mailbox_filter"] == {"state": "indexed"}
        assert query["query"]["mails"][0] == mail["mail"]
        assert client.get(f"/api/qa/conversations/{cid}").json()["turns"][0]["citations"] == turn["citations"]


@pytest.mark.timing
def test_stop_within_one_second_and_no_answer_saved(api):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        started = time.monotonic()
        assert client.post(f"/api/qa/turns/{ids['turn_id']}/stop").status_code == 200
        turn = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        assert time.monotonic() - started < 1
        assert turn["status"] == "stopped" and turn["answer_md"] is None
        api.release.set()
        wait_idle(app.state.qa_runner)
        stopped = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        assert stopped["answer_md"] is None
        # 중지 뒤에 끝난 호출의 토큰까지 끝난 턴에 맞춰 둔다.
        assert stopped["tokens"] == {"input": 1210, "cached_input": 500, "output": 35}


def test_retry_failed_turn(api):
    api.error = ConnectionError("비밀 오류")
    api.release.set()
    with api.connect() as (client, app):
        ids = ask(client)
        wait_idle(app.state.qa_runner)
        failed = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        assert failed["status"] == "failed"
        # 실패한 턴도 그때까지의 토큰 누적을 남긴다.
        assert failed["tokens"] == {"input": 1210, "cached_input": 500, "output": 35}
        api.error = None
        assert client.post(f"/api/qa/turns/{ids['turn_id']}/retry").json() == ids
        wait_idle(app.state.qa_runner)
        retried = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
        # 다시 시도는 0에서 다시 센다(같은 LLM 객체여도 시작 시점 기준값과의 차이).
        assert retried["status"] == "done"
        assert retried["tokens"] == {"input": 1210, "cached_input": 500, "output": 35}
        assert client.post(f"/api/qa/turns/{ids['turn_id']}/retry").status_code == 409


@pytest.mark.parametrize("running", [False, True])
def test_delete_conversation_stops_running_first(api, running):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        if not running:
            api.release.set()
            wait_idle(app.state.qa_runner)
        assert client.delete(f"/api/qa/conversations/{ids['conversation_id']}").status_code == 200
        api.release.set()
        wait_idle(app.state.qa_runner)
        assert client.get("/api/qa/conversations").json() == {"items": []}
        assert client.get(f"/api/qa/turns/{ids['turn_id']}").status_code == 404


def test_conversation_list_order_and_running_flag(api):
    with api.connect() as (client, _):
        first, _ = seed_answer(api)
        ids = ask(client)
        rows = client.get("/api/qa/conversations").json()["items"]
        assert [r["id"] for r in rows] == [ids["conversation_id"], first]
        assert [r["running"] for r in rows] == [True, False]


@pytest.mark.parametrize("action", ["exclude", "delete"])
def test_gone_mail_marked_in_citation(api, action):
    with api.connect() as (client, _):
        _, tid = seed_answer(api)
        store = Store(api.settings.data_dir)
        with store.batch() as conn:
            if action == "exclude":
                conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
            else:
                conn.execute("DELETE FROM mail WHERE id=1")
        store.close()
        citations = client.get(f"/api/qa/turns/{tid}").json()["citations"]
        assert citations[0]["mail"] == {"mail_id": 1, "gone": True}
        assert citations[1]["query"]["mails"] == [{"mail_id": 1, "gone": True}]


def test_limits_roundtrip_and_bounds(api):
    with api.connect() as (client, _):
        # 2026-11-29 사용자 결정: 메인 호출 기본 한도 8 → 20.
        assert client.get("/api/qa/settings").json()["limits"] == dict(
            max_calls=20,
            time_limit_s=300,
            evidence_mode="grader",
            parallel_subagents="off",
            auto_compact=True,
            auto_compact_pct=100,
            max_concurrent=3,
        )
        for limits in (dict(max_calls=2, time_limit_s=20), dict(max_calls=20, time_limit_s=600)):
            assert client.put("/api/qa/settings/limits", json=limits).status_code == 200
            assert client.get("/api/qa/settings").json()["limits"] == {
                **limits,
                "evidence_mode": "grader",
                "parallel_subagents": "off",
                "auto_compact": True,
                "auto_compact_pct": 100,
                "max_concurrent": 3,
            }
        for field, value in (
            ("max_calls", 1),
            ("max_calls", 21),
            ("time_limit_s", 19),
            ("time_limit_s", 601),
            ("auto_compact_pct", 0),
            ("auto_compact_pct", 101),
            ("max_concurrent", 0),
            ("max_concurrent", 9),
        ):
            response = client.put(
                "/api/qa/settings/limits", json={"max_calls": 8, "time_limit_s": 90, field: value}
            )
            assert response.status_code == 422 and response.json()["detail"][0]["loc"][-1] == field
        assert client.get("/api/qa/settings").json()["limits"] == dict(
            max_calls=20,
            time_limit_s=600,
            evidence_mode="grader",
            parallel_subagents="off",
            auto_compact=True,
            auto_compact_pct=100,
            max_concurrent=3,
        )
        assert (
            client.put(
                "/api/qa/settings/limits", json={"auto_compact": False, "auto_compact_pct": 73}
            ).status_code
            == 200
        )
        changed = client.put("/api/qa/settings/limits", json={"max_concurrent": 8})
        assert changed.json()["limits"]["max_concurrent"] == 8
        limits = client.put("/api/qa/settings/limits", json={"max_calls": 8}).json()["limits"]
        assert (limits["auto_compact"], limits["auto_compact_pct"]) == (False, 73)
        assert limits["max_concurrent"] == 8


def test_bulk_stage_change_touches_only_agent_stages(api):
    with api.connect() as (client, app):
        config = app.state.store.config
        save_stage(config, replace(load_stage(config, "qa_main"), tool_mode="json", max_tokens=4096))
        before = {s.stage: s for s in list_stages(config)}
        response = client.put("/api/qa/settings/stages", json={"endpoint": "ollama", "model": "fake-model"})
        assert response.status_code == 200
        assert len(response.json()["items"]) == len(AGENT_STAGES) == 8
        after = {s.stage: s for s in list_stages(config)}
        for name, stage in after.items():
            assert stage == (
                replace(before[name], endpoint="ollama", model="fake-model")
                if name in AGENT_STAGES
                else before[name]
            )
        snapshot = config.path("settings.yaml").read_text(encoding="utf-8")
        bad = client.put("/api/qa/settings/stages", json={"endpoint": "missing", "model": "fake"})
        assert bad.status_code == 422 and bad.json()["detail"][0]["loc"][-1] == "endpoint"
        assert config.path("settings.yaml").read_text(encoding="utf-8") == snapshot


@pytest.mark.parametrize("enabled", [False, True])
def test_trace_status_reflects_env(api, monkeypatch, enabled):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1" if enabled else "0")
    with api.connect() as (client, _):
        settings = client.get("/api/qa/settings").json()
        assert settings["trace"] == {
            "enabled": enabled,
            "mode": "on" if enabled else "off",
            "source": "env",
            "directory": str(trace.directory(api.settings.data_dir)),
            "retention_days": 7,
            "max_total_mb": 500,
        }
        # 환경 변수가 우선하면 저장은 하되 실제 상태와 출처를 그대로 돌려준다.
        put = client.put("/api/qa/settings/trace", json={"enabled": not enabled})
        assert put.status_code == 200 and put.json()["source"] == "env" and put.json()["enabled"] is enabled
        ids = ask(client)
        assert client.get("/api/qa/settings").json()["running_turn_id"] == ids["turn_id"]


def test_trace_setting_defaults_on_and_put_roundtrip(api, monkeypatch):
    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    with api.connect() as (client, _):
        assert client.get("/api/qa/settings").json()["trace"]["enabled"] is True
        put = client.put("/api/qa/settings/trace", json={"enabled": False})
        assert put.status_code == 200 and put.json()["enabled"] is False and put.json()["source"] == "setting"
        assert client.get("/api/qa/settings").json()["trace"] == put.json()
        assert client.put("/api/qa/settings/trace", json={"enabled": "yes"}).status_code == 422
        assert client.put("/api/qa/settings/trace", json={"enabled": True, "x": 1}).status_code == 422
        # 한도 저장이 상세 기록 설정을 지우지 않는다.
        limits = client.get("/api/qa/settings").json()["limits"]
        assert client.put("/api/qa/settings/limits", json=limits).status_code == 200
        assert client.get("/api/qa/settings").json()["trace"]["enabled"] is False


def test_turn_trace_span_and_delete_conversation_removes_trace_files(api):
    with api.connect() as (client, _):
        cid, tid = seed_answer(api)
        url = f"/api/qa/turns/{tid}/trace"
        missing = client.get(url)
        assert missing.status_code == 404 and missing.json()["detail"] == "trace_missing"
        assert client.get(f"{url}/span", params={"id": "m1"}).json()["detail"] == "trace_missing"
        recorder = trace.Recorder(trace.turn_path(api.settings.data_dir, tid), "on")
        recorder.record(dict(kind="tool", phase="start", span="t:a", parent="m1", name="explore"))
        recorder.record(
            dict(
                kind="tool",
                phase="end",
                span="t:a",
                parent="m1",
                name="explore",
                status="done",
                result="일반 글자 <script>",
            )
        )
        recorder.finish({"status": "done"}, failed=False)
        index = client.get(url).json()
        assert index["version"] == 2 and index["status"] == "done"
        assert index["records"][1]["result"] == {"chars": len("일반 글자 <script>")}
        span = client.get(f"{url}/span", params={"id": "t:a"}).json()
        assert span["turn_id"] == tid and span["span"] == "t:a"
        assert [r["phase"] for r in span["records"]] == ["start", "end"]
        assert span["records"][1]["result"] == "일반 글자 <script>"
        gone = client.get(f"{url}/span", params={"id": "t:none"})
        assert gone.status_code == 404 and gone.json()["detail"] == "span_missing"
        assert client.get(f"{url}/span").status_code == 422
        assert client.delete(f"/api/qa/conversations/{cid}").status_code == 200
        assert trace.read(api.settings.data_dir, tid) == []
        assert client.get(url).status_code == 404


def test_running_local_turn_and_its_poll_count_as_activity(api):
    with api.connect() as (client, _):
        client.get("/api/qa/settings")
        assert not api.activity
        assert client.post("/api/qa/ask", json={"question": ""}).status_code == 422
        assert client.get("/api/qa/turns/999").status_code == 404
        assert not api.activity
        ids = ask(client)
        assert api.entered.wait(3)
        assert api.activity
        before = len(api.activity)
        client.get(f"/api/qa/turns/{ids['turn_id']}")
        assert len(api.activity) > before
        api.release.set()


def test_host_origin_checks_apply(api):
    with api.connect() as (client, _):
        assert client.get("/api/qa/settings", headers={"host": "evil.test"}).status_code == 400
        assert (
            client.post(
                "/api/qa/ask", json={"question": "질문"}, headers={"origin": "https://evil.test"}
            ).status_code
            == 403
        )
        assert not api.activity


def test_startup_marks_interrupted_turns_failed_and_closes_runner(api):
    data, config = api.settings.data_dir, api.settings.config_dir
    open_store(data, config).close()
    with closing(open_chat_store(data, config)) as chat, chat.batch() as conn:
        _, tid = persistence.create_turn(conn, "재시작 전 질문")
        _, other = persistence.create_turn(conn, "재시작 전 두 번째 질문")
        removed, removed_turn = persistence.create_turn(conn, "삭제 대상 대화")
        conn.execute("INSERT INTO qa_turn_mail VALUES (?,10)", (removed_turn,))
    with closing(Store(data)) as mail, mail.batch() as conn:
        publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "user"})
    with api.connect() as (client, app):
        assert client.get(f"/api/qa/conversations/{removed}").status_code == 404
        for interrupted in (tid, other):
            turn = client.get(f"/api/qa/turns/{interrupted}").json()
            assert turn["status"] == "failed" and turn["error"] == "interrupted"
            assert turn["events"][-1]["error"] == "interrupted"
            assert turn["process"]["events"] == turn["events"]
        ids = ask(client)
        assert api.entered.wait(2)
        api.release.set()
        wait_idle(app.state.qa_runner)
        runner = app.state.qa_runner
    with pytest.raises(RuntimeError, match="runner_closed"):
        runner.start(None, "닫힌 뒤 질문")
    assert ids["turn_id"] > tid


@pytest.mark.parametrize("path", ["conversations/999", "turns/999", "conversations/no", "turns/no"])
def test_unknown_or_invalid_id(api, path):
    with api.connect() as (client, _):
        assert client.get("/api/qa/" + path).status_code == (404 if path.endswith("999") else 422)


def test_rename_and_events_poll_sse(api):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        cid, tid = ids["conversation_id"], ids["turn_id"]
        before = client.get(f"/api/qa/conversations/{cid}").json()["updated_at"]
        renamed = client.patch(f"/api/qa/conversations/{cid}", json={"title": "  새 이름  "})
        assert renamed.status_code == 200
        value = client.get(f"/api/qa/conversations/{cid}").json()
        assert value["title"] == "새 이름" and value["updated_at"] == before
        for title in (" ", "x" * 101):
            response = client.patch(f"/api/qa/conversations/{cid}", json={"title": title})
            assert response.status_code == 422
            assert response.json()["detail"][0]["loc"][-1] == "title"
        assert client.patch("/api/qa/conversations/999999", json={"title": "이름"}).status_code == 404
        first = client.get(f"/api/qa/turns/{tid}").json()["events"]
        assert first and first[0]["type"] == "stage"
        assert not client.get(f"/api/qa/turns/{tid}?after={first[-1]['seq']}").json()["events"]
        api.release.set()
        wait_idle(app.state.qa_runner)
        done = client.get(f"/api/qa/turns/{tid}").json()
        assert done["events"][-1]["type"] == "end"
        assert done["process"]["events"] == done["events"]
        response = client.get(f"/api/qa/turns/{tid}/events", headers={"Last-Event-ID": str(first[-1]["seq"])})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert '"type":"end"' in response.text
        assert f"id: {first[0]['seq']}\n" not in response.text
        assert client.get(f"/api/qa/turns/{tid}/events?after={done['events'][-1]['seq']}").text == ""


@pytest.mark.parametrize("merge", ["finished", "live"])
def test_reconnect_after_fragments_merge_neither_drops_nor_duplicates(api, merge):
    # finished: 호출이 끝난 뒤 다른 사건으로 상한을 넘긴다. live: 흐르는 호출의 조각만으로 상한을 넘긴다.
    count, api.filler = (6, 500) if merge == "finished" else (600, 0)
    api.fragments = [f"생각{n} " for n in range(count)]
    api.mid, api.go = Event(), Event()

    def thinking(events):
        return "".join(e["text"] for e in events if e["type"] == "thinking_delta")

    def merge(left, right):
        return sorted({e["seq"]: e for e in [*left, *right]}.values(), key=lambda e: e["seq"])

    with api.connect() as (client, _app):
        tid = ask(client)["turn_id"]
        assert api.mid.wait(5)
        held = client.get(f"/api/qa/turns/{tid}").json()["events"]
        cursor = held[-1]["seq"]
        half = len(api.fragments) // 2
        assert thinking(held) == "".join(api.fragments[:half])
        api.go.set()
        assert api.entered.wait(5)
        polled = client.get(f"/api/qa/turns/{tid}?after={cursor}").json()["events"]
        # 합친 사건은 마지막 조각 번호를 쓰고, 커서 뒤 글만 준다.
        running = next(r for r in api.runners[-1]._requests.values() if r.turn_id == tid)
        assert any(e.get("_parts") for e in running.events.events)
        assert thinking(polled) == "".join(api.fragments[half:])
        assert thinking(merge(held, polled)) == "".join(api.fragments)
        api.release.set()
        response = client.get(f"/api/qa/turns/{tid}/events", headers={"Last-Event-ID": str(cursor)})
        streamed = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert thinking(held + streamed) == "".join(api.fragments)
        saved_poll = client.get(f"/api/qa/turns/{tid}?after={cursor}").json()["events"]
        assert thinking(merge(held, saved_poll)) == "".join(api.fragments)
        process = client.get(f"/api/qa/turns/{tid}").json()["process"]
        assert thinking(process["events"]) == "".join(api.fragments)
        assert "_parts" not in json.dumps(process) and "event_parts" not in process


@pytest.mark.parametrize("ending", ["stop", "timeout", "failure"])
def test_terminal_events_saved_and_retry_clears(api, ending):
    with api.connect() as (client, app):
        ids = ask(client)
        assert api.entered.wait(2)
        tid = ids["turn_id"]
        runner = app.state.qa_runner
        if ending == "stop":
            client.post(f"/api/qa/turns/{tid}/stop")
        elif ending == "timeout":
            timeout_turn(runner, tid)
        else:
            api.error = RuntimeError("private_details")
            api.release.set()
            wait_idle(runner)
        turn = client.get(f"/api/qa/turns/{tid}").json()
        assert turn["events"][-1]["type"] == "end"
        assert turn["events"][-1]["status"] == turn["status"]
        assert turn["process"]["events"] == turn["events"]
        assert "private_details" not in json.dumps(turn)
        old_end = turn["events"][-1]["seq"]
        api.release.set()
        wait_idle(runner)
        api.release.clear()
        api.entered.clear()
        api.error = None
        assert client.post(f"/api/qa/turns/{tid}/retry").status_code == 200
        assert api.entered.wait(2)
        current = client.get(f"/api/qa/turns/{tid}").json()
        assert current["events"][0]["seq"] == 1
        assert all(e["type"] != "end" for e in current["events"])
        assert current["process"] == {} and current["events"][-1]["seq"] < old_end
        api.release.set()
        wait_idle(runner)


def test_sse_host_origin_and_missing_and_after(api):
    with api.connect() as (client, app):
        ids = ask(client)
        tid = ids["turn_id"]
        assert client.get(f"/api/qa/turns/{tid}/events", headers={"Host": "evil.example"}).status_code in (
            400,
            403,
        )
        assert client.get(
            f"/api/qa/turns/{tid}/events", headers={"Origin": "http://evil.example"}
        ).status_code in (400, 403)
        assert client.get("/api/qa/turns/999999/events").status_code == 404
        assert client.get(f"/api/qa/turns/{tid}/events?after=-1").status_code == 422
        api.release.set()
        wait_idle(app.state.qa_runner)
        events = client.get(f"/api/qa/turns/{tid}").json()["events"]
        response = client.get(f"/api/qa/turns/{tid}/events?after=0", headers={"Last-Event-ID": "99999"})
        assert [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ] == events


@pytest.mark.parametrize("ending", ["done", "stopped", "failed", "timeout"])
@pytest.mark.parametrize("source_kind", ["ledger_ids", "activity_ids"])
def test_all_ledger_sources_are_tracked_on_every_ending(api, ending, source_kind):
    with api.connect() as (client, app):
        source = open_store(api.settings.data_dir, api.settings.config_dir)
        try:
            with source.batch() as conn:
                conn.execute("INSERT INTO mail(id,subject,created_at) VALUES(10,'synthetic','2026-11-21')")
            setattr(api, source_kind, [10])
            api.draft_text = "synthetic_private"
            ids = ask(client)
            assert api.entered.wait(2)
            if ending == "stopped":
                client.post(f"/api/qa/turns/{ids['turn_id']}/stop")
            elif ending == "timeout":
                timeout_turn(app.state.qa_runner, ids["turn_id"])
            else:
                if ending == "failed":
                    api.error = RuntimeError("synthetic")
                api.release.set()
                wait_idle(app.state.qa_runner)
            with (
                closing(open_chat_store(source.data_dir, source.config.config_dir)) as chat,
                closing(chat.reader()) as conn,
            ):
                assert [
                    r[0]
                    for r in conn.execute(
                        "SELECT mail_id FROM qa_turn_mail WHERE turn_id=?", (ids["turn_id"],)
                    )
                ] == [10]
            with source.batch() as conn:
                publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "user"})
            assert client.get(f"/api/qa/conversations/{ids['conversation_id']}").status_code == 404
        finally:
            api.release.set()
            wait_idle(app.state.qa_runner)
            source.close()


@pytest.mark.parametrize("ending", ["done", "stopped", "failed", "timeout"])
@pytest.mark.parametrize("source_kind", ["ledger_ids", "activity_ids"])
def test_deleted_source_race_scrubs_event_text_on_every_ending(api, ending, source_kind):
    with api.connect() as (client, app):
        source = open_store(api.settings.data_dir, api.settings.config_dir)
        try:
            with source.batch() as conn:
                conn.execute("INSERT INTO mail(id,subject,created_at) VALUES(10,'synthetic','2026-11-21')")
            setattr(api, source_kind, [10])
            api.draft_text = "synthetic_private"
            ids = ask(client)
            assert api.entered.wait(2)
            with (
                closing(open_chat_store(source.data_dir, source.config.config_dir)) as chat,
                chat.batch() as conn,
            ):
                persistence.save_process(
                    conn,
                    ids["turn_id"],
                    {
                        "removed": [
                            dict(
                                text="synthetic_removed",
                                reason="unsupported",
                                evidence=[1],
                                attributed=True,
                                layer="mail",
                            )
                        ]
                    },
                )
            with source.batch() as conn:
                conn.execute("DELETE FROM mail WHERE id=10")
            if ending == "stopped":
                client.post(f"/api/qa/turns/{ids['turn_id']}/stop")
            elif ending == "timeout":
                timeout_turn(app.state.qa_runner, ids["turn_id"])
            else:
                if ending == "failed":
                    api.error = RuntimeError("synthetic")
                api.release.set()
                wait_idle(app.state.qa_runner)
            turn = client.get(f"/api/qa/turns/{ids['turn_id']}").json()
            assert turn["status"] == "failed" and turn["error"] == "source_gone"
            assert turn["answer_md"] is None
            assert turn["process"]["removed"] == []
            assert "synthetic_private" not in json.dumps(turn)
            assert "subagent_private" not in json.dumps(turn)
            assert turn["events"][-1]["error"] == "source_gone"
        finally:
            api.release.set()
            wait_idle(app.state.qa_runner)
            source.close()


def test_live_source_gone_stream_publishes_only_redacted_failure(api, monkeypatch):
    published = []
    end = EventBuffer.end

    def record_end(buffer, status, error=None, detail=None, failure=None):
        end(buffer, status, error, detail, failure)
        published.append(buffer.snapshot()["events"])

    monkeypatch.setattr(EventBuffer, "end", record_end)
    with (
        api.connect() as (client, app),
        closing(open_store(api.settings.data_dir, api.settings.config_dir)) as source,
    ):
        with source.batch() as conn:
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES(10,'synthetic','2026-11-21')")
        api.activity_ids = [10]
        tid = ask(client)["turn_id"]
        assert api.entered.wait(2)
        watching = Event()
        status = app.state.qa_runner.status

        def observe_status(turn_id, after=0):
            answer = status(turn_id, after)
            watching.set()
            return answer

        monkeypatch.setattr(app.state.qa_runner, "status", observe_status)
        with ThreadPoolExecutor(max_workers=1) as receiver:
            stream = receiver.submit(client.get, f"/api/qa/turns/{tid}/events")
            try:
                assert watching.wait(2)
                with source.batch() as conn:
                    conn.execute("DELETE FROM mail WHERE id=10")
                client.post(f"/api/qa/turns/{tid}/stop").raise_for_status()
            finally:
                api.release.set()
            response = stream.result(timeout=5)
        response.raise_for_status()
        data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert (data[-1]["type"], data[-1]["status"], data[-1]["error"]) == ("end", "failed", "source_gone")
        (events,) = published
        assert (events[-1]["status"], events[-1].get("error")) == ("failed", "source_gone")
        assert "subagent_private" not in json.dumps(events)


def test_stream_ends_even_when_end_recording_fails(api, monkeypatch):
    """end 기록이 예외를 내도 최소 end 사건이 나가고 턴이 실패로 닫혀 스트림이 끝난다."""

    def broken_end(buffer, *args, **kwargs):
        raise RuntimeError("end 기록 실패")

    monkeypatch.setattr(EventBuffer, "end", broken_end)
    with api.connect() as (client, app):
        tid = ask(client)["turn_id"]
        assert api.entered.wait(2)
        with ThreadPoolExecutor(max_workers=1) as receiver:
            stream = receiver.submit(client.get, f"/api/qa/turns/{tid}/events")
            api.release.set()
            response = stream.result(timeout=10)
        data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert (data[-1]["type"], data[-1]["status"], data[-1]["error"]) == ("end", "failed", "internal")
        assert data[-1]["failure"]["code"] == "internal.exception"
        wait_idle(app.state.qa_runner)
        turn = client.get(f"/api/qa/turns/{tid}").json()
        assert (turn["status"], turn["error"], turn["failure"]["code"]) == (
            "failed",
            "internal",
            "internal.exception",
        )
        assert turn["events"][-1]["type"] == "end"


def test_observed_draft_source_replacement_follows_committed_purge_event(api):
    with api.connect() as (client, app):
        source = open_store(api.settings.data_dir, api.settings.config_dir)
        try:
            with source.batch() as conn:
                for mid in (10, 20):
                    conn.execute(
                        "INSERT INTO mail(id,subject,created_at) VALUES(?,'synthetic','2026-11-21')", (mid,)
                    )
            api.ledger_ids, api.draft_text = [10], "synthetic_private"
            ids = ask(client)
            assert api.entered.wait(2)
            api.release.set()
            wait_idle(app.state.qa_runner)
            with source.batch() as conn:
                publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "restored_replaced", "by": 20})
            assert client.get(f"/api/qa/conversations/{ids['conversation_id']}").status_code == 200
            with (
                closing(open_chat_store(source.data_dir, source.config.config_dir)) as chat,
                closing(chat.reader()) as conn,
            ):
                assert [r[0] for r in conn.execute("SELECT mail_id FROM qa_turn_mail")] == [20]
            with source.batch() as conn:
                publish(conn, MAIL_PURGED, {"mail_id": 20, "reason": "user"})
            assert client.get(f"/api/qa/conversations/{ids['conversation_id']}").status_code == 404
        finally:
            source.close()


def test_evidence_mode_roundtrip_and_preserve_when_omitted(api):
    with api.connect() as (client, _):
        path = "/api/qa/settings/limits"
        limits = dict(max_calls=8, time_limit_s=90)
        saved = client.put(path, json={**limits, "evidence_mode": "direct"})
        assert saved.status_code == 200
        assert saved.json()["limits"]["evidence_mode"] == "direct"
        assert client.put(path, json={**limits, "max_calls": 9}).json()["limits"]["evidence_mode"] == "direct"
        assert client.put(path, json={**limits, "evidence_mode": "invalid"}).status_code == 422
        assert client.get("/api/qa/settings").json()["limits"] == dict(
            max_calls=9,
            time_limit_s=90,
            evidence_mode="direct",
            parallel_subagents="off",
            auto_compact=True,
            auto_compact_pct=100,
            max_concurrent=3,
        )


def test_limits_put_without_parallel_keeps_saved_value(api):
    with api.connect() as (client, _):
        path = "/api/qa/settings/limits"
        limits = dict(max_calls=8, time_limit_s=90)
        saved = client.put(path, json={**limits, "parallel_subagents": "auto"})
        assert saved.json()["limits"]["parallel_subagents"] == "auto"
        assert client.put(path, json=limits).json()["limits"]["parallel_subagents"] == "auto"
        assert (
            client.put(path, json={**limits, "parallel_subagents": "off"}).json()["limits"][
                "parallel_subagents"
            ]
            == "off"
        )


def test_parallel_subagents_rejects_unknown(api):
    with api.connect() as (client, _):
        response = client.put(
            "/api/qa/settings/limits", json={"max_calls": 8, "time_limit_s": 90, "parallel_subagents": "on"}
        )
        assert response.status_code == 422


def test_turn_api_reads_legacy_explore_trace(api):
    with api.connect() as (client, _app):
        _, tid = seed_answer(api, process={"steps": [{"tool": "explore", "reader": {"model_calls": 2}}]})
        turn = client.get(f"/api/qa/turns/{tid}").json()
        assert turn["process"]["steps"] == [{"tool": "explore", "explore": {"model_calls": 2}}]


def test_tools_catalog_and_toggle(api):
    with api.connect() as (client, _):
        agents = client.get("/api/qa/tools").json()["agents"]
        assert [a["stage"] for a in agents] == ["qa_main", "qa_explore", "qa_semantic_search"]
        saved = client.put("/api/qa/tools/qa_main", json={"tools": {"list_unreplied": False}})
        assert saved.status_code == 200
        main = {t["name"]: t for t in saved.json()["agents"][0]["tools"]}
        assert main["list_unreplied"]["enabled"] is False
        again = {t["name"]: t for t in client.get("/api/qa/tools").json()["agents"][0]["tools"]}
        assert again["list_unreplied"]["enabled"] is False
        assert (
            client.put("/api/qa/tools/qa_main", json={"tools": {"submit_answer": False}}).status_code == 422
        )
        assert client.put("/api/qa/tools/qa_unknown", json={}).status_code == 404


def test_catalog_lists_invocation(api):
    with api.connect() as (client, _):

        def main():
            return client.get("/api/qa/tools").json()["agents"][0]

        before = main()
        path = api.settings.config_dir / "skills" / "manual" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            "---\nname: manual\ndescription: 설명\ninvocation: user\nmode: interactive\n---\n절차",
            encoding="utf-8",
        )
        after = main()
        assert {s["name"]: (s["invocation"], s["mode"]) for s in after["skills"]}["manual"] == (
            "user",
            "interactive",
        )
        assert sum(t["chars"] for t in after["tools"] if t["enabled"]) == sum(
            t["chars"] for t in before["tools"] if t["enabled"]
        )


def test_tools_api_merges_changes_and_rejects_invalid_updates(api):
    path = "/api/qa/tools/qa_main"
    with api.connect() as (client, _):
        first = client.put(
            path, json={"tools": {"list_unreplied": False}, "skills": {"period_digest": False}}
        )
        assert first.status_code == 200
        second = client.put(path, json={"tools": {"list_mails": False}})
        assert second.status_code == 200
        main = second.json()["agents"][0]
        assert {
            tool["name"] for tool in main["tools"] if not tool["configured_enabled"] and not tool["auto"]
        } == {"list_unreplied", "list_mails"}
        assert next(skill for skill in main["skills"] if skill["name"] == "period_digest")["enabled"] is False
        assert client.get("/api/qa/tools").json() == second.json()
        assert client.put(path, json={"tools": {"submit_answer": False}}).status_code == 422
        assert client.put(path, json={"tools": {"list_mails": "true"}}).status_code == 422
        assert client.put("/api/qa/tools/qa_unknown", json={}).status_code == 404
        assert (
            client.put("/api/qa/tools/qa_explore", json={"skills": {"period_digest": True}}).status_code
            == 422
        )
        assert client.get("/api/qa/tools").json() == second.json()


def test_tools_api_uses_saved_evidence_mode(api):
    from mailmgr.features.qa.tools import DIRECT_SEARCH

    with api.connect() as (client, _):
        initial = {tool["name"]: tool for tool in client.get("/api/qa/tools").json()["agents"][0]["tools"]}
        assert client.put("/api/qa/settings/limits", json={"evidence_mode": "direct"}).status_code == 200
        updated = {tool["name"]: tool for tool in client.get("/api/qa/tools").json()["agents"][0]["tools"]}
        assert updated["semantic_search"]["description"] == DIRECT_SEARCH.description
        assert not initial["recall"]["enabled"] and updated["recall"]["enabled"]


def test_tools_api_rejects_unknown_changes_but_allows_removing_old_names(api):
    path = "/api/qa/tools/qa_main"
    with api.connect() as (client, app):
        config = app.state.store.config
        config.set("qa.agents.qa_main.disabled_tools", ["gone_tool"])
        for url, change in [
            (path, {"gone_tool": False}),
            ("/api/qa/tools/qa_explore", {"list_mails": False}),
            ("/api/qa/tools/qa_semantic_search", {"sh": True}),
            ("/api/qa/tools/qa_semantic_search", {"sh": False}),
        ]:
            assert client.put(url, json={"tools": change}).status_code == 422
        assert config.get("qa.agents.qa_main.disabled_tools") == ["gone_tool"]
        assert client.put(path, json={"tools": {"gone_tool": True}}).status_code == 200
        assert config.get("qa.agents.qa_main.disabled_tools") == []
