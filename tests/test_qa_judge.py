"""채점 기본 단계·연결, 채점 조립, `qa eval --rejudge`. 실제 CLI·외부 API는 부르지 않는다."""

import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from mailmgr.app import cli
from mailmgr.app.assembly import open_eval_store, open_store
from mailmgr.core.llm import Endpoint, EndpointKind, LlmGateway, MemoryCredentialStore
from mailmgr.core.llm.config import list_endpoints, list_models, load_stage, save_endpoint, save_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.features.qa import evaluation, summary_scoring


@pytest.fixture
def store(tmp_path):
    store = open_store(tmp_path / "data", tmp_path / "config")
    yield store
    store.close()


def test_default_judge_stages_local_and_external(store):
    # 평소 채점(로컬)은 그대로다.
    local = load_stage(store.config, "qa_eval_judge")
    assert (local.endpoint, local.model, local.effort, local.timeout) == ("ollama", "gemma4:e4b", None, 30)
    judge = load_stage(store.config, "qa_eval_judge_external")
    assert (judge.endpoint, judge.model, judge.effort, judge.timeout) == ("codex", "gpt-6-luna", "low", 120)
    backup = load_stage(store.config, "qa_eval_judge_backup")
    assert (backup.endpoint, backup.model, backup.timeout) == ("claude-code", "claude-haiku-5-5", 120)
    assert (
        backup.system_prompt == judge.system_prompt == local.system_prompt == package_prompt("qa_eval_judge")
    )
    assert backup.max_tokens == judge.max_tokens == local.max_tokens == 512
    assert backup.response_format == judge.response_format == local.response_format == "json"
    endpoints = {ep.name: ep for ep in list_endpoints(store.config)}
    assert (endpoints["codex"].kind, endpoints["codex"].base_url) == (EndpointKind.CODEX_EXEC, "codex")
    assert (endpoints["claude-code"].kind, endpoints["claude-code"].base_url) == (
        EndpointKind.CLAUDE_CLI,
        "claude",
    )
    models = {(m.endpoint, m.model): m.used_by for m in list_models(store.config)}
    assert models[("codex", "gpt-6-luna")] == ("qa_eval_judge_external",)
    assert models[("claude-code", "claude-haiku-5-5")] == ("qa_eval_judge_backup",)


def test_user_edited_judge_stage_is_kept(store):
    edited = load_stage(store.config, "qa_eval_judge_external")
    from dataclasses import replace

    save_stage(store.config, replace(edited, model="gpt-6", effort="high", timeout=60))
    judge = load_stage(store.config, "qa_eval_judge_external")
    assert (judge.endpoint, judge.model, judge.effort, judge.timeout) == ("codex", "gpt-6", "high", 60)


def test_backup_stage_label_and_general_group(tmp_path):
    from fastapi.testclient import TestClient

    from mailmgr.app.build.api import STAGE_LABELS
    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app

    assert STAGE_LABELS["qa_eval_judge_external"] == "답변 판정(외부)"
    assert STAGE_LABELS["qa_eval_judge_backup"] == "답변 판정(대체)"
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        stages = {row["stage"]: row for row in client.get("/api/llm/stages").json()["items"]}
        assert (
            stages["qa_eval_judge_backup"]["group"] == stages["qa_eval_judge_external"]["group"] == "general"
        )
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
        chat_factory=lambda ep, st, key: Chat(stage=st.stage),
        config=store.config,
    )
    monkeypatch.setattr(qa, "LlmGateway", lambda *args, **kwargs: gateway)


YES = '{"items":[{"expected":"3 dB","present":true}],"correct":true}'


def test_build_judge_local_uses_local_stage_and_loads_model(store, tmp_path, monkeypatch):
    from mailmgr.app import qa

    gateway_for(store, tmp_path, {"qa_eval_judge": YES}, monkeypatch)
    lease = Lease()
    judges = qa.build_judge(store.data_dir, store.config, lease)
    assert judges.mode == "local" and judges.backup is None
    assert judges.primary("합성 질문", ["3 dB"], "3dB") is True
    assert lease.models == ["gemma4:e4b"]  # 로컬 채점은 지금처럼 채점 모델을 올린다(GPU 임대)


def test_build_judge_local_sends_summary_questions_to_external_stages(store, tmp_path, monkeypatch):
    from mailmgr.app import qa
    from mailmgr.features.qa import summary_scoring

    reply = '{"points":[{"n":1,"covered":true,"line":1}],"forbidden":[]}'
    seen = []
    gateway_for(
        store,
        tmp_path,
        {"qa_eval_judge_external": RuntimeError("usage limit"), "qa_eval_judge_backup": reply},
        monkeypatch,
        seen,
    )
    judges = qa.build_judge(store.data_dir, store.config, Lease())
    assert judges.mode == "local" and judges.summary_mode == "external"
    request = summary_scoring.SummaryRequest(
        "요약",
        {1: summary_scoring.SummaryPoint("요점", True, ("값",), (1,))},
        (),
        (summary_scoring.SummaryUnit(1, "단위", (1,)),),
    )
    with pytest.raises(Exception):  # noqa: B017 — 기본(외부) 실패는 예외로 알린다
        judges.summary_primary(request)
    assert judges.summary_backup is not None
    assert judges.summary_backup(request).points == {1: 1}
    stages = [r[0] for r in store.writer.execute("SELECT stage FROM ai_run ORDER BY id")]
    assert "qa_eval_judge" not in stages and {"qa_eval_judge_external", "qa_eval_judge_backup"} <= set(stages)


def test_build_judge_external_returns_primary_and_backup_stages(store, tmp_path, monkeypatch):
    from mailmgr.app import qa

    seen = []
    gateway_for(
        store,
        tmp_path,
        {"qa_eval_judge_external": RuntimeError("usage limit"), "qa_eval_judge_backup": YES},
        monkeypatch,
        seen,
    )
    lease = Lease()
    judges = qa.build_judge(store.data_dir, store.config, lease, mode="external")
    assert isinstance(judges, evaluation.Judges) and judges.mode == "external"
    with pytest.raises(Exception):  # noqa: B017 — 기본 채점 실패는 예외로 알린다
        judges.primary("합성 질문", ["3 dB"], "3dB")
    assert judges.backup is not None and judges.backup("합성 질문", ["3 dB"], "3dB") is True
    # 채점 단계가 로컬이 아니면 GPU 임대(모델 올리기)를 하지 않는다.
    assert lease.models == []
    rows = store.writer.execute("SELECT stage,endpoint,model FROM ai_run ORDER BY id").fetchall()
    assert {tuple(r) for r in rows} == {
        ("qa_eval_judge_external", "codex", "gpt-6-luna"),
        ("qa_eval_judge_backup", "claude-code", "claude-haiku-5-5"),
    }
    assert seen.count("qa_eval_judge_external") == 2  # 재시도 1번 포함


@pytest.mark.parametrize("local_endpoint", ["ollama", "ollama-alias"])
def test_local_judge_calls_run_one_at_a_time(store, judge_gateway, local_endpoint):
    from mailmgr.app import qa

    # 외부 채점 단계를 로컬 Ollama로 바꿔도 동시 채점끼리 GPU 임대를 다투지 않게 하나씩 보낸다.
    if local_endpoint == "ollama-alias":
        save_endpoint(
            store.config,
            Endpoint(local_endpoint, EndpointKind.OPENAI, "http://127.0.0.1:11434"),
        )
    stage = load_stage(store.config, "qa_eval_judge_external")
    save_stage(store.config, replace(stage, endpoint=local_endpoint, model="gemma4:e4b", effort=None))
    backup = load_stage(store.config, "qa_eval_judge_backup")
    save_stage(store.config, replace(backup, endpoint="first"))
    lock = threading.Lock()
    running = peak = 0

    def slow(endpoint, stage, payload):
        nonlocal running, peak
        assert endpoint == local_endpoint
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return YES

    judge_gateway(slow)
    lease = Lease()
    judges = qa.build_judge(
        store.data_dir, store.config, lease, mode="external", endpoints=("first", "second")
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: judges.primary("q", ["3 dB"], "3dB"), range(4))) == [True] * 4
    assert peak == 1 and lease.models == ["gemma4:e4b"] * 4


def test_release_skips_all_judge_stages(store, monkeypatch):
    from dataclasses import replace

    from mailmgr.app import assembly, qa

    names = {"qa_eval_judge", "qa_eval_judge_external", "qa_eval_judge_backup"}
    for name in names:
        save_stage(
            store.config, replace(load_stage(store.config, name), endpoint="ollama", model="gemma4:e4b")
        )
    released = []
    monkeypatch.setattr(assembly, "release_model", lambda conn, stage, config: released.append(stage))
    monkeypatch.setattr("mailmgr.features.interpretation.adapters.ollama.is_off", lambda url: False)
    qa.release_qa_models(store)
    assert released and not names & set(released)


def test_release_asks_a_stopped_ollama_only_once(store, monkeypatch):
    """꺼진 Ollama에 단계마다 물으면 평가가 끝나기까지 2초씩 늘어난다(2026-12-12)."""
    from dataclasses import replace

    from mailmgr.app import assembly, qa

    for name in ("qa_main", "qa_explore", "qa_verify"):
        save_stage(
            store.config, replace(load_stage(store.config, name), endpoint="ollama", model="gemma4:e4b")
        )
    asked = []
    monkeypatch.setattr(assembly, "release_model", lambda *_: pytest.fail("꺼진 서버에 내리기를 보냄"))
    monkeypatch.setattr(
        "mailmgr.features.interpretation.adapters.ollama.is_off", lambda url: asked.append(url) or True
    )
    qa.release_qa_models(store)
    assert len(asked) == 1


def test_is_off_means_only_a_refused_local_address():
    import socket

    from mailmgr.features.interpretation.adapters.ollama import is_off

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        assert not is_off(url)  # 받기만 하고 답하지 않는 바쁜 서버도 켜진 것이다
    assert is_off(url)
    assert not is_off("https://llm.example.test/v1")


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


@pytest.fixture
def judge_gateway(store, tmp_path, monkeypatch):
    from mailmgr.app import qa

    # 대체 규칙·칸 나눔 시험은 `nvidia` 연결이 없을 때의 채점 단계(로컬·codex·claude)를 저장해 두고 본다.
    for name in ("qa_eval_judge", "qa_eval_judge_external", "qa_eval_judge_backup"):
        save_stage(store.config, load_stage(store.config, name))

    for name, url in (
        ("first", "http://first.invalid"),
        ("second", "http://second.invalid"),
        ("third", "http://third.invalid"),
        ("nvidia", "http://127.0.0.1:8767/v1"),
    ):
        save_endpoint(store.config, Endpoint(name, EndpointKind.OPENAI, url))

    def use(reply):
        class Chat(BaseChatModel):
            endpoint: str
            stage: str

            @property
            def _llm_type(self):
                return "fake"

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                response = reply(self.endpoint, self.stage, json.loads(messages[-1].content))
                return ChatResult(generations=[ChatGeneration(message=AIMessage(response))])

        gateway = LlmGateway(
            MemoryCredentialStore(),
            chat_factory=lambda ep, st, key: Chat(endpoint=ep.name, stage=st.stage),
            config=store.config,
        )
        monkeypatch.setattr(qa, "LlmGateway", lambda *a, **kw: gateway)

    return use


def write_judge_report(path, count):
    rows = [dict(rejudge_rows()[0], id=str(index)) for index in range(count)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("source", "selection", "expected_endpoints"),
    [
        ("first", "first,sec?nd,third", ("first", "second", "third")),
        ("nvidia", "nvidia:9", ("nvidia",) * 9),
    ],
)
def test_rejudge_uses_all_simultaneous_judge_lanes(
    store, tmp_path, judge_gateway, source, selection, expected_endpoints
):
    stage = load_stage(store.config, "qa_eval_judge")
    save_stage(store.config, replace(stage, endpoint=source))
    report = write_judge_report(tmp_path / "base.jsonl", 2 * len(expected_endpoints))
    originals = report.read_bytes()
    lock = threading.Lock()
    ready = threading.Event()
    running = Counter()
    seen = Counter()
    peak = 0

    def reply(endpoint, stage, payload):
        nonlocal peak
        with lock:
            running[endpoint] += 1
            seen[endpoint] += 1
            peak = max(peak, running.total())
            if running.total() == len(expected_endpoints):
                ready.set()
        try:
            ready.wait(3)
            return YES
        finally:
            with lock:
                running[endpoint] -= 1

    judge_gateway(reply)
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(store.data_dir),
            "--config-dir",
            str(store.config.config_dir),
            "--rejudge",
            str(report),
            "--endpoints",
            selection,
        ]
    )
    rows = [
        json.loads(line)["score"]
        for line in (tmp_path / "base.rejudged-local.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert peak == len(expected_endpoints)
    assert set(seen) == set(expected_endpoints)
    assert Counter(row["judge_endpoint"] for row in rows) == seen
    assert {row["judge_by"] for row in rows} == {"local"}
    assert report.read_bytes() == originals


def test_judge_retry_can_use_another_lane(store, tmp_path, judge_gateway, monkeypatch):
    from mailmgr.app import qa

    stage = load_stage(store.config, "qa_eval_judge")
    save_stage(store.config, replace(stage, endpoint="first"))
    report = write_judge_report(tmp_path / "base.jsonl", 1)
    seen = []

    def reply(endpoint, stage, payload):
        seen.append(endpoint)
        return '{"invalid":true}' if endpoint == "first" else YES

    judge_gateway(reply)
    monkeypatch.setattr(evaluation, "JUDGE_RETRY_DELAYS", (0.0,))
    judge = qa.build_judge(store.data_dir, store.config, endpoints=("first", "second", "third"))
    output, _ = evaluation.rejudge_report(report, judge)
    score = json.loads(output.read_text(encoding="utf-8"))["score"]
    assert seen[0] == "first" and seen[-1] == "second"
    assert score["judged_correct"] is True
    assert (score["judge_by"], score["judge_endpoint"]) == ("local", "second")


@pytest.mark.parametrize("endpoints", [(), ("first", "second", "third")])
def test_unmatched_external_stage_keeps_four_workers(store, tmp_path, judge_gateway, endpoints):
    from mailmgr.app import qa

    report = write_judge_report(tmp_path / "base.jsonl", 4)
    barrier = threading.Barrier(4, timeout=5)

    def reply(endpoint, stage, payload):
        assert endpoint == "codex"
        barrier.wait()
        return YES

    judge_gateway(reply)
    judge = qa.build_judge(store.data_dir, store.config, mode="external", endpoints=endpoints)
    output, scored = evaluation.rejudge_report(report, judge)
    assert scored["judged_correct"] == 4
    rows = [json.loads(line)["score"] for line in output.read_text(encoding="utf-8").splitlines()]
    assert all(score["judge_by"] == "external" and "judge_endpoint" not in score for score in rows)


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

    modes = []
    monkeypatch.setattr(
        qa,
        "build_judge",
        lambda *a, **kw: modes.append(kw.get("mode")) or evaluation.Judges(primary, backup, kw["mode"]),
    )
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
            "--judge",
            "external",
        ]
    )
    assert modes == ["external"]
    assert [p.read_bytes() for p in reports] == originals
    first = [
        json.loads(x)
        for x in (tmp_path / "one.rejudged-external.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    second = [
        json.loads(x)
        for x in (tmp_path / "two.rejudged-external.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [r["score"]["judged_correct"] for r in first] == [True, False]
    assert [r["score"]["judge_by"] for r in second] == ["backup", "backup"]
    out = capsys.readouterr().out
    assert "one.rejudged-external.jsonl" in out and "판정 정확" in out and "대체 채점 2문항" in out
    assert "채점 external" in out
    assert "2회 평균 판정 정확 0.50문항 (최소 0, 최대 1)" in out
    results_store = open_eval_store(store.data_dir, store.config.config_dir)
    try:
        assert persistence.get_eval(results_store.writer) is None
    finally:
        results_store.close()


def test_cli_rejudge_rejects_answer_options(store, tmp_path, capsys):
    path = tmp_path / "r.jsonl"
    path.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as done:
        cli.main(["qa", "eval", "--data-dir", str(store.data_dir), "--rejudge", str(path), "--repeat", "2"])
    assert done.value.code == 1
    assert "--rejudge" in capsys.readouterr().err


def test_cli_rejudge_defaults_to_local_judge(store, tmp_path, monkeypatch, capsys):
    from mailmgr.app import qa

    path = tmp_path / "base.jsonl"
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rejudge_rows()), encoding="utf-8"
    )
    modes = []
    monkeypatch.setattr(
        qa,
        "build_judge",
        lambda *a, **kw: modes.append(kw.get("mode")) or evaluation.Judges(lambda *x: True),
    )
    cli.main(["qa", "eval", "--data-dir", str(store.data_dir), "--rejudge", str(path)])
    assert modes == ["local"]
    out_file = tmp_path / "base.rejudged-local.jsonl"
    rows = [json.loads(x) for x in out_file.read_text(encoding="utf-8").splitlines()]
    assert [r["score"]["judge_by"] for r in rows] == ["local", "local"]
    assert "채점 local" in capsys.readouterr().out


@pytest.mark.parametrize("endpoints", [(), ("first", "second")])
def test_summary_external_judge_shares_fallback_with_fact_judge(
    store, tmp_path, monkeypatch, judge_gateway, endpoints
):
    from mailmgr.app import qa

    question = evaluation.Question(
        "s",
        "thread_summary",
        (evaluation.QuestionTurn("요약", (10,)),),
        summary_scoring.SummarySpec(
            tuple(summary_scoring.SummaryPoint(f"요점 {i}", True, (f"값 {i}",), (10,)) for i in range(1, 6)),
            (summary_scoring.ForbiddenPoint("옛 값", "old_value"),),
        ),
    )
    row = rejudge_rows()[0]
    row.update(
        id="s",
        type="thread_summary",
        questions=["요약"],
        turns=[dict(question="요약", answer_md="값 1 값 2 값 3 값 4 다른 표현 [1](#cite-1)")],
        summary_units=[dict(n=1, text="값 1 값 2 값 3 값 4 다른 표현", mail_ids=[10])],
    )
    path = tmp_path / "mixed.jsonl"
    path.write_text(
        "\n".join(json.dumps(r) for r in [rejudge_rows()[0], row, rejudge_rows()[1]]), encoding="utf-8"
    )
    messages_seen = []
    stages_seen = []
    if endpoints:
        for name, endpoint in (("qa_eval_judge_external", "first"), ("qa_eval_judge_backup", "second")):
            save_stage(store.config, replace(load_stage(store.config, name), endpoint=endpoint))

    class Chat(BaseChatModel):
        stage: str
        endpoint: str

        @property
        def _llm_type(self):
            return "fake"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            messages_seen.append((self.stage, self.endpoint, [m.content for m in messages]))
            if self.stage == "qa_eval_judge_external":
                payload = json.loads(messages[1].content)
                # 보내지 않은 요점 번호는 판정 실패다(빠진 요점은 실패가 아니다).
                bad = '{"points":[{"n":9,"covered":true,"line":1}],"forbidden":[]}'
                reply = bad if "points" in payload else '{"wrong":true}'
            elif "points" in json.loads(messages[1].content):
                reply = '{"points":[{"n":5,"covered":true,"line":1}],"forbidden":[{"n":1,"asserted":false}]}'
            else:
                reply = YES
            return ChatResult(generations=[ChatGeneration(message=AIMessage(reply))])

    def factory(endpoint, stage, key):
        stages_seen.append((stage.stage, stage.max_tokens, endpoint.name))
        return Chat(stage=stage.stage, endpoint=endpoint.name)

    gateway = LlmGateway(MemoryCredentialStore(), chat_factory=factory, config=store.config)
    monkeypatch.setattr(qa, "LlmGateway", lambda *args, **kwargs: gateway)
    monkeypatch.setattr(evaluation, "JUDGE_CONCURRENCY", 1)
    lease = Lease()
    kwargs = {"endpoints": endpoints} if endpoints else {}
    judges = qa.build_judge(store.data_dir, store.config, lease, mode="external", **kwargs)
    out, scored = evaluation.rejudge_report(path, judges, [question])
    assert scored["summary_passed"] == 1 and scored["judge_backup"] == 3 and scored["judge_failed"] == 0
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert rows[1]["score"]["judge_by"] == "backup"
    if endpoints:
        assert rows[1]["score"]["judge_endpoint"] == next(
            endpoint
            for stage, endpoint, messages in messages_seen
            if stage.endswith("backup") and "points" in json.loads(messages[1])
        )
    else:
        assert [stage for stage, _, _ in messages_seen].count("qa_eval_judge_external") == 4
    assert {tokens for _, tokens, _ in stages_seen} == {512, 1024}
    prompt, payload = next(
        m[:2] for stage, _, m in messages_seen if stage.endswith("backup") and "points" in json.loads(m[1])
    )
    assert prompt == package_prompt("qa_eval_summary_judge")
    assert json.loads(payload) == {
        "question": "요약",
        "points": [{"n": 5, "text": "요점 5"}],
        "forbidden": [{"n": 1, "text": "옛 값", "kind": "old_value"}],
        "units": [{"n": 1, "text": "값 1 값 2 값 3 값 4 다른 표현"}],
    }
    assert lease.models == []


def test_judge_stages_default_to_nemotron_when_the_nvidia_endpoint_exists(store):
    save_endpoint(store.config, Endpoint("nvidia", EndpointKind.OPENAI, "http://127.0.0.1:1/v1"))
    for name in ("qa_eval_judge", "qa_eval_judge_external", "qa_eval_judge_backup"):
        stage = load_stage(store.config, name)
        assert (stage.endpoint, stage.model) == ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b")
        assert (stage.effort, stage.max_tokens, stage.timeout, stage.thinking) == (None, 1024, 60, False)
        assert stage.system_prompt == package_prompt("qa_eval_judge")
    # 사용자가 저장한 단계는 그대로다.
    save_stage(store.config, replace(load_stage(store.config, "qa_eval_judge"), endpoint="ollama", model="m"))
    assert (
        load_stage(store.config, "qa_eval_judge").endpoint,
        load_stage(store.config, "qa_eval_judge").model,
    ) == (
        "ollama",
        "m",
    )
    # 다른 단계의 기본값은 바뀌지 않는다.
    assert load_stage(store.config, "qa_main").endpoint == "ollama"
