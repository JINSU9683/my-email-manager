"""질문 API 계약과 서버 수명. 모델·검색 호출은 합성 실행으로 대체한다."""

import json
import time
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.qa_read import QaReader
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.llm import load_stage, save_stage
from mailmgr.core.llm.config import list_stages
from mailmgr.core.store import Store
from mailmgr.features.qa import runner as execution
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.domain.answer import Answer, Citation, Excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage

AGENT_STAGES = {"qa_main", "qa_evidence", "qa_reader", "qa_verify", "qa_inquiry", "qa_compact", "qa_coverage"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    state = SimpleNamespace(
        entered=Event(), release=Event(), error=None, activity=[], runners=[], used=TokenUsage()
    )
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(BuildWorker, "activity", lambda self: state.activity.append(1))
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)

    def run(*args, **kwargs):
        kwargs["progress"]("verify")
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
            return SimpleNamespace(
                read=QaReader(conn, store.data_dir, store.config),
                llm=SimpleNamespace(usage=lambda: state.used),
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
    with api.connect() as (client, _app):
        monkeypatch.setattr(SearchRuntime, "close", lambda self: pytest.fail("서버 검색 런타임을 닫음"))
        source = open_store(api.settings.data_dir, api.settings.config_dir)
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


def test_ask_while_running_409_with_reason(api):
    with api.connect() as (client, _):
        ask(client)
        response = client.post("/api/qa/ask", json={"question": "두 번째"})
        assert response.status_code == 409
        assert "실행 중" in response.json()["detail"]
        assert len(client.get("/api/qa/conversations").json()["items"]) == 1


@pytest.mark.parametrize("question", ["", "  \n", "비밀" * 1001])
def test_question_length_422_with_field(api, question):
    with api.connect() as (client, _):
        response = client.post("/api/qa/ask", json={"question": question})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"][-1] == "question"
        assert "비밀" not in response.text
        assert client.get("/api/qa/conversations").json() == {"items": []}


def seed_answer(api):
    store = open_store(api.settings.data_dir, api.settings.config_dir)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,subject,is_restored,created_at) VALUES(1,'합성 제목',1,'now')")
        conn.execute("INSERT INTO triage_override VALUES(1,'indexed','now')")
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
            conn, tid, answer, process={"steps": [{"tool": "find_evidence", "forced": True}]}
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
        assert turn["process"]["steps"] == [{"tool": "find_evidence", "forced": True}]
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
        assert client.get("/api/qa/settings").json()["limits"] == dict(max_calls=8, time_limit_s=90)
        for limits in (dict(max_calls=2, time_limit_s=20), dict(max_calls=20, time_limit_s=600)):
            assert client.put("/api/qa/settings/limits", json=limits).status_code == 200
            assert client.get("/api/qa/settings").json()["limits"] == limits
        for field, value in (
            ("max_calls", 1),
            ("max_calls", 21),
            ("time_limit_s", 19),
            ("time_limit_s", 601),
        ):
            response = client.put(
                "/api/qa/settings/limits", json={"max_calls": 8, "time_limit_s": 90, field: value}
            )
            assert response.status_code == 422 and response.json()["detail"][0]["loc"][-1] == field
        assert client.get("/api/qa/settings").json()["limits"] == dict(max_calls=20, time_limit_s=600)


def test_bulk_stage_change_touches_only_seven_agent_stages(api):
    with api.connect() as (client, app):
        config = app.state.store.config
        save_stage(config, replace(load_stage(config, "qa_main"), tool_mode="json", max_tokens=4096))
        before = {s.stage: s for s in list_stages(config)}
        response = client.put("/api/qa/settings/stages", json={"endpoint": "ollama", "model": "fake-model"})
        assert response.status_code == 200
        assert len(response.json()["items"]) == 7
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
            "directory": str(trace.directory(api.settings.data_dir)),
        }
        ids = ask(client)
        assert client.get("/api/qa/settings").json()["running_turn_id"] == ids["turn_id"]


def test_turn_trace_and_delete_conversation_removes_trace_files(api, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    with api.connect() as (client, _):
        cid, tid = seed_answer(api)
        url = f"/api/qa/turns/{tid}/trace"
        assert client.get(url).status_code == 404
        trace.Writer(api.settings.data_dir, tid).write({"kind": "tool", "text": "일반 글자 <script>"})
        lines = client.get(url).json()["lines"]
        assert json.loads(lines[0])["text"] == "일반 글자 <script>"
        assert client.delete(f"/api/qa/conversations/{cid}").status_code == 200
        assert trace.read(api.settings.data_dir, tid) == []
        assert client.get(url).status_code == 404


def test_ask_and_poll_count_as_activity(api):
    with api.connect() as (client, _):
        client.get("/api/qa/settings")
        assert not api.activity
        assert client.post("/api/qa/ask", json={"question": ""}).status_code == 422
        assert api.activity
        before = len(api.activity)
        client.get("/api/qa/turns/999")
        assert len(api.activity) > before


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
    store = open_store(api.settings.data_dir, api.settings.config_dir)
    with store.batch() as conn:
        _, tid = persistence.create_turn(conn, "재시작 전 질문")
    store.close()
    with api.connect() as (client, app):
        turn = client.get(f"/api/qa/turns/{tid}").json()
        assert turn["status"] == "failed" and turn["error"] == "interrupted"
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
