"""채점 기본 단계·연결, 채점 조립, `qa eval --rejudge`. 실제 CLI·외부 API는 부르지 않는다."""

import json
import threading
import time

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from mailmgr.app import cli
from mailmgr.app.assembly import open_store
from mailmgr.core.llm import EndpointKind, LlmGateway, MemoryCredentialStore
from mailmgr.core.llm.config import list_endpoints, list_models, load_stage, save_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.features.qa import evaluation


@pytest.fixture
def store(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    yield store
    store.close()


def test_default_judge_stages_use_cli_connections(store):
    judge = load_stage(store.config, "qa_eval_judge")
    assert (judge.endpoint, judge.model, judge.effort, judge.timeout) == ("codex", "gpt-6-luna", "low", 120)
    backup = load_stage(store.config, "qa_eval_judge_backup")
    assert (backup.endpoint, backup.model, backup.timeout) == ("claude-code", "claude-haiku-5-5", 120)
    assert backup.system_prompt == judge.system_prompt == package_prompt("qa_eval_judge")
    assert backup.max_tokens == judge.max_tokens == 512
    assert backup.response_format == judge.response_format == "json"
    endpoints = {ep.name: ep for ep in list_endpoints(store.config)}
    assert (endpoints["codex"].kind, endpoints["codex"].base_url) == (EndpointKind.CODEX_EXEC, "codex")
    assert (endpoints["claude-code"].kind, endpoints["claude-code"].base_url) == (
        EndpointKind.CLAUDE_CLI,
        "claude",
    )
    models = {(m.endpoint, m.model): m.used_by for m in list_models(store.config)}
    assert models[("codex", "gpt-6-luna")] == ("qa_eval_judge",)
    assert models[("claude-code", "claude-haiku-5-5")] == ("qa_eval_judge_backup",)


def test_user_edited_judge_stage_is_kept(store):
    edited = load_stage(store.config, "qa_eval_judge")
    from dataclasses import replace

    save_stage(store.config, replace(edited, endpoint="ollama", model="gemma4:e4b", effort=None, timeout=30))
    judge = load_stage(store.config, "qa_eval_judge")
    assert (judge.endpoint, judge.model, judge.effort, judge.timeout) == ("ollama", "gemma4:e4b", None, 30)


def test_backup_stage_label_and_general_group(tmp_path):
    from fastapi.testclient import TestClient

    from mailmgr.app.build.api import STAGE_LABELS
    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app

    assert STAGE_LABELS["qa_eval_judge_backup"] == "답변 판정(대체)"
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        stages = {row["stage"]: row for row in client.get("/api/llm/stages").json()["items"]}
        assert stages["qa_eval_judge_backup"]["group"] == "general"
        assert stages["qa_eval_judge_backup"]["endpoint"] == "claude-code"
        endpoint = {"name": "claude-y", "kind": "claude_cli", "base_url": "claude"}
        assert client.post("/api/llm/endpoints", json=endpoint).status_code == 200
        bad = client.post("/api/llm/endpoints", json={**endpoint, "base_url": "claude\nx"})
        assert bad.status_code == 400
        manual = client.post("/api/llm/endpoints/discover", json=endpoint).json()
        assert manual["listing_supported"] is False


class Lease:
    def __init__(self):
        self.models = []

    def query_use(self, model, reclaim=False):
        from contextlib import contextmanager

        @contextmanager
        def use():
            self.models.append(model)
            yield True

        return use()


def gateway_for(store, tmp_path, reply_by_stage, monkeypatch, seen=None):
    """단계마다 정해 둔 응답(또는 예외)을 주는 가짜 채팅 모델 게이트웨이."""
    from mailmgr.app import qa

    class Chat(BaseChatModel):
        stage: str

        @property
        def _llm_type(self):
            return "fake"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if seen is not None:
                seen.append(self.stage)
            reply = reply_by_stage[self.stage]
            if callable(reply):
                reply = reply()
            if isinstance(reply, Exception):
                raise reply
            return ChatResult(generations=[ChatGeneration(message=AIMessage(reply))])

    gateway = LlmGateway(
        MemoryCredentialStore(),
        tmp_path / "logs",
        chat_factory=lambda ep, st, key: Chat(stage=st.stage),
        config=store.config,
    )
    monkeypatch.setattr(qa, "LlmGateway", lambda *args, **kwargs: gateway)


YES = '{"items":[{"expected":"3 dB","present":true}],"correct":true}'


def test_build_judge_returns_primary_and_backup_stages(store, tmp_path, monkeypatch):
    from mailmgr.app import qa

    seen = []
    gateway_for(
        store,
        tmp_path,
        {"qa_eval_judge": RuntimeError("usage limit"), "qa_eval_judge_backup": YES},
        monkeypatch,
        seen,
    )
    lease = Lease()
    judges = qa.build_judge(store.data_dir, store.config, lease)
    assert isinstance(judges, evaluation.Judges)
    with pytest.raises(Exception):  # noqa: B017 — 기본 채점 실패는 예외로 알린다
        judges.primary("합성 질문", ["3 dB"], "3dB")
    assert judges.backup is not None and judges.backup("합성 질문", ["3 dB"], "3dB") is True
    # 채점 단계가 로컬이 아니면 GPU 임대(모델 올리기)를 하지 않는다.
    assert lease.models == []
    rows = store.writer.execute("SELECT stage,endpoint,model FROM ai_run ORDER BY id").fetchall()
    assert {tuple(r) for r in rows} == {
        ("qa_eval_judge", "codex", "gpt-6-luna"),
        ("qa_eval_judge_backup", "claude-code", "claude-haiku-5-5"),
    }
    assert seen.count("qa_eval_judge") == 2  # 재시도 1번 포함


def test_local_judge_calls_run_one_at_a_time(store, tmp_path, monkeypatch):
    from dataclasses import replace

    from mailmgr.app import qa

    stage = load_stage(store.config, "qa_eval_judge")
    save_stage(store.config, replace(stage, endpoint="ollama", model="gemma4:e4b", effort=None))
    lock = threading.Lock()
    running = peak = 0

    def slow():
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return YES

    gateway_for(store, tmp_path, {"qa_eval_judge": slow}, monkeypatch)
    lease = Lease()
    judges = qa.build_judge(store.data_dir, store.config, lease)
    threads = [threading.Thread(target=judges.primary, args=("q", ["3 dB"], "3dB")) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1 and lease.models == ["gemma4:e4b"] * 4


def test_release_skips_both_judge_stages(store, monkeypatch):
    from dataclasses import replace

    from mailmgr.app import assembly, qa

    for name in ("qa_eval_judge", "qa_eval_judge_backup"):
        save_stage(
            store.config, replace(load_stage(store.config, name), endpoint="ollama", model="gemma4:e4b")
        )
    released = []
    monkeypatch.setattr(assembly, "release_model", lambda conn, stage, config: released.append(stage))
    qa.release_qa_models(store)
    assert released and not {"qa_eval_judge", "qa_eval_judge_backup"} & set(released)


def rejudge_rows():
    def row(qid, answer, judged):
        return dict(
            id=qid,
            type="body",
            turns=[dict(question=f"질문 {qid}", answer_md=answer)],
            score=dict(
                citation_correct=True,
                unknown=False,
                answer_correct=False,
                judged_correct=judged,
                judge_failed=False,
                unknown_correct=None,
                seconds=1.0,
                calls=2,
                unsourced_units=0,
                research_over_two=0,
                failed=False,
                input_tokens=10,
                cached_input_tokens=0,
                output_tokens=2,
            ),
            questions=[f"질문 {qid}"],
            must_contain=["3 dB"],
        )

    return [row("a", "3dB [1](#cite-1)", False), row("b", "4dB", False)]


def test_cli_rejudge_writes_new_files_prints_summary_and_saves_nothing(store, tmp_path, monkeypatch, capsys):
    from mailmgr.app import qa
    from mailmgr.features.qa import store as persistence

    reports = []
    for name in ("one", "two"):
        path = tmp_path / f"{name}.jsonl"
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rejudge_rows()), encoding="utf-8"
        )
        reports.append(path)
    originals = [p.read_bytes() for p in reports]
    calls = []

    def primary(question, expected, answer):
        calls.append(question)
        if len(calls) > 2:
            raise RuntimeError("usage limit")
        return question == "질문 a"

    def backup(question, expected, answer):
        return False

    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: evaluation.Judges(primary, backup))
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: pytest.fail("답변을 다시 받음"))
    # 성공(종료 코드 0)이면 SystemExit 없이 돌아온다.
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(store.data_dir),
            "--config-dir",
            str(store.config.config_dir),
            "--rejudge",
            str(reports[0]),
            "--rejudge",
            str(reports[1]),
        ]
    )
    assert [p.read_bytes() for p in reports] == originals
    first = [
        json.loads(x) for x in (tmp_path / "one.rejudged.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    second = [
        json.loads(x) for x in (tmp_path / "two.rejudged.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [r["score"]["judged_correct"] for r in first] == [True, False]
    assert [r["score"]["judge_by"] for r in second] == ["backup", "backup"]
    out = capsys.readouterr().out
    assert "one.rejudged.jsonl" in out and "판정 정확" in out and "대체 채점 2문항" in out
    assert "2회 평균 판정 정확 0.50문항 (최소 0, 최대 1)" in out
    conn = store.reader()
    try:
        assert persistence.get_eval(conn) is None
    finally:
        conn.close()


def test_cli_rejudge_rejects_answer_options(store, tmp_path, capsys):
    path = tmp_path / "r.jsonl"
    path.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as done:
        cli.main(["qa", "eval", "--data-dir", str(store.data_dir), "--rejudge", str(path), "--repeat", "2"])
    assert done.value.code == 1
    assert "--rejudge" in capsys.readouterr().err
