"""실제 벤더 CLI 없이 stdin, 인자, 임시 파일과 자식 수명을 확인한다."""

import base64
import json
import sys
from dataclasses import replace
from pathlib import Path
from threading import Timer
from time import monotonic, sleep

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.llm import DataClass, Endpoint, EndpointKind, LlmGateway, MemoryCredentialStore, StageConfig
from mailmgr.core.llm.config import load_stage, save_endpoint, save_stage
from mailmgr.core.llm.tools import ToolSpec

PNG = b"synthetic-png"
IMAGE = HumanMessage(
    content=[
        {"type": "text", "text": "합성 이미지"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + base64.b64encode(PNG).decode()},
        },
        "끝",
    ]
)
TOOL = ToolSpec("find", "합성 검색", {"type": "object", "properties": {"query": {"type": "string"}}})

FAKE_SCRIPT = r"""
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

directory, mode, *args = sys.argv[1:]
directory = Path(directory)
def flag(name, default=None):
    return args[args.index(name) + 1] if name in args else default

stdin = sys.stdin.buffer.read().decode("utf-8")
codex = args[0] == "exec"
work = Path(flag("--cd", os.getcwd()))
schema_path = flag("--output-schema")
schema = json.loads(Path(schema_path).read_text(encoding="utf-8")) if schema_path else (
    json.loads(flag("--json-schema")) if "--json-schema" in args else None
)
images = [Path(args[i+1]) for i, arg in enumerate(args) if arg == "-i"]
record = {
    "args": args, "stdin": stdin, "work": str(work), "listing": list(map(str, work.iterdir())),
    "schema": schema, "images": [p.read_bytes().hex() for p in images],
    "image_files": [str(p) for p in work.parent.glob("image-*")],
}
if mode == "wait":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    record.update(pid=os.getpid(), child_pid=child.pid)
count = len(list(directory.glob("call-*.json")))
record_file = directory / "record.tmp"
record_file.write_text(json.dumps(record), encoding="utf-8")
record_file.replace(directory / f"call-{count}.json")
if mode == "wait":
    time.sleep(30)
if mode == "fail":
    sys.stderr.write("private synthetic input echoed")
    sys.exit(1)
result = json.loads((directory / "replies.json").read_text(encoding="utf-8"))[count]
text = result if isinstance(result, str) else json.dumps(result)
if codex:
    Path(flag("--output-last-message")).write_text(text, encoding="utf-8")
    if mode != "no-usage":
        usage = {"input_tokens": 12, "cached_input_tokens": 2, "output_tokens": 3}
        print(json.dumps({
            "type": "turn.completed", "usage": usage
        }))
    sys.exit(0)
if flag("--output-format") == "stream-json":
    print(json.dumps({"type": "system", "subtype": "init"}))
if schema and not isinstance(result, str):
    print(json.dumps({"type": "result", "structured_output": result, "result": "", "usage": {
        "input_tokens": 9, "cache_creation_input_tokens": 1, "cache_read_input_tokens": 2, "output_tokens": 3
    }}))
else:
    print(json.dumps({"type": "result", "result": text}))
"""


@pytest.fixture
def fake_cli(monkeypatch, tmp_path):
    from mailmgr.core.llm import claude_cli, codex

    script = tmp_path / "fake_cli.py"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")

    def install(replies, mode="reply"):
        root = tmp_path / f"cli-{len(list(tmp_path.glob('cli-*')))}"
        root.mkdir()
        (root / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
        for module in (claude_cli, codex):
            monkeypatch.setattr(
                module, "resolve_executable", lambda _: (sys.executable, str(script), str(root), mode)
            )
        return root

    return install


def records(root):
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(root.glob("call-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    ]


def setup_gateway(store, kind, **config):
    save_endpoint(store.config, Endpoint("fake", kind, "fake-cli"))
    save_stage(store.config, StageConfig("fake_stage", "fake", "fake-model", **config))
    return LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", config=store.config)


@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
@pytest.mark.parametrize("tool_mode", ["native", "json"])
def test_cli_tools_use_schema_and_json_history(fake_cli, tmp_path, kind, tool_mode):
    root = fake_cli(
        [
            {"calls": [{"tool": "find", "args": {"query": "a"}}]},
            {"calls": [{"tool": "find", "args": json.dumps({"query": c})} for c in "abc"]},
        ]
    )
    store = open_store(tmp_path / "data")
    try:
        gateway = setup_gateway(store, kind, tool_mode=tool_mode)

        def invoke(messages):
            with store.batch() as conn:
                return gateway.invoke(conn, "fake_stage", messages, DataClass.PUBLIC, tools=[TOOL])

        first = invoke([HumanMessage("질문")])
        assert first.status == "done" and first.message is None
        assert [call.args for call in first.tool_calls] == [{"query": "a"}]
        second = invoke(
            [
                AIMessage("", tool_calls=[{"id": "call", "name": "find", "args": {"query": "a"}}]),
                ToolMessage("합성 결과", tool_call_id="call"),
            ]
        )
        assert second.status == "done" and second.message is None
        assert [call.args for call in second.tool_calls] == [{"query": c} for c in "abc"]
        first_record, second_record = records(root)
        calls = first_record["schema"]["properties"]["calls"]
        assert (calls["minItems"], calls["maxItems"]) == (1, 3)
        assert calls["items"]["properties"]["tool"]["enum"] == ["find"]
        assert '"tool": "find"' in second_record["stdin"]
        assert "도구 결과(find)\n합성 결과" in second_record["stdin"]
        assert not Path(first_record["work"]).parent.exists()
        with store.reader() as conn:
            assert [
                tuple(row)
                for row in conn.execute(
                    "SELECT input_tokens,cached_input_tokens,output_tokens FROM ai_run ORDER BY id"
                )
            ] == [(12, 2, 3), (12, 2, 3)]
    finally:
        store.close()


@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
def test_cli_invalid_call_retries_without_storing_content(fake_cli, tmp_path, kind):
    root = fake_cli(
        [
            {"calls": [{"tool": "unregistered", "args": "{}"}]},
            {"calls": [{"tool": "find", "args": "[]"}]},
            {"calls": [{"tool": "find", "args": "{}"}] * 4},
            {"calls": [{"tool": "find", "args": "{}"}] * 2},
        ]
    )
    store = open_store(tmp_path / "data")
    try:
        gateway = setup_gateway(store, kind, retries=3, retry_prompt="다시 시도")
        with store.batch() as conn:
            result = gateway.invoke(
                conn, "fake_stage", [HumanMessage("합성")], DataClass.PUBLIC, tools=[TOOL]
            )
            assert result.status == "done" and result.attempts == 4 and len(result.tool_calls) == 2
            assert [tuple(row) for row in conn.execute("SELECT status,error FROM ai_run ORDER BY id")] == [
                *[("failed", "InvalidResponse")] * 3,
                ("done", None),
            ]
        assert "다시 시도" in records(root)[-1]["stdin"]
    finally:
        store.close()


@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
@pytest.mark.parametrize("mode", ["reply", "fail"])
def test_cli_json_image_transport_and_cleanup(fake_cli, tmp_path, kind, mode):
    root = fake_cli([{"correct": True}], mode)
    store = open_store(tmp_path / "data")
    try:
        gateway = setup_gateway(store, kind, response_format="json", retries=0)
        with store.batch() as conn:
            result = gateway.invoke(conn, "fake_stage", [IMAGE], DataClass.PUBLIC, validate=json.loads)
            if mode == "reply":
                assert json.loads(result.text) == {"correct": True}
            else:
                assert result.status == "failed" and "private" not in result.text
        (call,) = records(root)
        assert call["schema"] is None  # 속성 없는 객체 스키마는 Codex가 거부하고 Claude는 {}를 준다
        args = call["args"]
        assert call["listing"] == [] and not Path(call["work"]).parent.exists()
        assert len(call["image_files"]) == 1 and not Path(call["image_files"][0]).exists()
        if kind == EndpointKind.CODEX_EXEC:
            assert call["images"] == [PNG.hex()]
            assert Path(args[args.index("-i") + 1]).exists() is False
            assert args[args.index("--sandbox") + 1] == "read-only"
            assert {
                "--json",
                "--ignore-user-config",
                "--ignore-rules",
                "--ephemeral",
                "--skip-git-repo-check",
            } <= set(args)
            assert "[이미지 1]" in call["stdin"]
        else:
            assert args[args.index("--input-format") + 1] == "stream-json"
            assert args[args.index("--tools") + 1] == args[args.index("--setting-sources") + 1] == ""
            assert {"--strict-mcp-config", "--no-session-persistence"} <= set(args)
            content = json.loads(call["stdin"])["message"]["content"]
            assert "[이미지 1]" in content[0]["text"]
            assert base64.b64decode(content[1]["source"]["data"]) == PNG
    finally:
        store.close()


@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
def test_cli_json_object_retries_and_missing_usage_stays_empty(fake_cli, tmp_path, kind):
    fake_cli(["[]", '{"correct": true}'], "no-usage")
    store = open_store(tmp_path / "data")
    try:
        gateway = setup_gateway(store, kind, response_format="json", retries=1)
        with store.batch() as conn:
            result = gateway.invoke(conn, "fake_stage", [HumanMessage("합성 질문")], DataClass.PUBLIC)
            assert result.status == "done" and result.attempts == 2
            assert json.loads(result.text) == {"correct": True}
            assert [
                tuple(row)
                for row in conn.execute(
                    "SELECT status,error,input_tokens,cached_input_tokens,output_tokens"
                    " FROM ai_run ORDER BY id"
                )
            ] == [("failed", "InvalidResponse", None, None, None), ("done", None, None, None, None)]
    finally:
        store.close()


def process_exited(pid):
    if sys.platform == "win32":
        import pywintypes
        import win32api
        import win32con
        import win32event

        try:
            process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        except pywintypes.error as exc:
            if exc.winerror == 87:  # 이미 끝나 PID를 열 수 없다.
                return True
            raise
        try:
            return win32event.WaitForSingleObject(process, 500) == win32event.WAIT_OBJECT_0
        finally:
            process.Close()

    status = Path(f"/proc/{pid}/stat")
    return not status.exists() or status.read_text().split(") ", 1)[1].startswith("Z ")


@pytest.mark.timing
@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
@pytest.mark.parametrize("by", ["cancelled", "stage", "question"])
def test_cli_stops_process_tree_and_cleans_images_within_two_seconds(fake_cli, tmp_path, kind, by):
    from threading import Event

    root = fake_cli([], "wait")
    store = open_store(tmp_path / "data")
    cancel = Event()
    timer = Timer(0.5, cancel.set)
    try:
        gateway = setup_gateway(store, kind, timeout=0.5 if by == "stage" else 60)
        call = gateway.prepare(
            "fake_stage",
            [IMAGE],
            DataClass.PUBLIC,
            wait_limit=0.5 if by == "question" else None,
            cancelled=cancel.is_set,
        )
        if by == "cancelled":
            timer.start()
        started = monotonic()
        detached = call.run_detached()
        assert monotonic() - started < 2.5
        assert detached.error is not None and len(detached.rows) == 1
        (record,) = records(root)
        assert all(process_exited(record[key]) for key in ("pid", "child_pid"))
        assert not Path(record["work"]).parent.exists()
    finally:
        timer.cancel()
        store.close()


QA_STAGES = (
    "qa_main",
    "qa_explore",
    "qa_semantic_search",
    "qa_inquiry",
    "qa_verify",
    "qa_coverage",
    "qa_compact",
)


def make_runner(tmp_path, kind):
    from features.qa.conftest import add_mail
    from features.qa.fakes import BODY, FakeRead, FakeSearch, candidates
    from mailmgr.app.qa_llm import QaLlm
    from mailmgr.features.qa.ports import Deps, FileRef
    from mailmgr.features.qa.runner import QaRunner

    store = open_store(tmp_path / "data")
    kind_names = {EndpointKind.CODEX_EXEC: "fake-codex", EndpointKind.CLAUDE_CLI: "fake-claude"}
    try:
        config = store.config
        with store.batch() as conn:
            add_mail(conn, 1, body=BODY)
        for cli, name in kind_names.items():
            save_endpoint(config, Endpoint(name, cli, "fake-cli"))
        for stage in (*QA_STAGES, "qa_image"):
            current = load_stage(config, stage)
            other = EndpointKind.CLAUDE_CLI if kind == EndpointKind.CODEX_EXEC else EndpointKind.CODEX_EXEC
            endpoint = kind_names[other if stage in {"qa_image", "qa_semantic_search"} else kind]
            save_stage(config, replace(current, model=stage, endpoint=endpoint, num_ctx=24576, retries=0))
    finally:
        store.close()

    def deps(store):
        read = FakeRead()
        read.mails[1] = replace(
            read.mails[1], files=(FileRef("diagram", 7, "합성 그림", "image", True, "합성 납품 도면"),)
        )
        candidates(read, 1)
        gateway = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", config=config)
        return Deps(read, FakeSearch(read), QaLlm(store, gateway))

    return QaRunner(tmp_path / "data", deps, config=config)


def called(tool, **args):
    return {"tool": tool, "args": json.dumps(args, ensure_ascii=False)}


def response(tool, **args):
    return {"calls": [called(tool, **args)]}


def poll(predicate, timeout=5):
    deadline = monotonic() + timeout
    while not predicate() and monotonic() < deadline:
        sleep(0.01)
    assert predicate()


@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
def test_all_qa_stages_use_fake_clis_with_image_and_followup(fake_cli, tmp_path, kind):
    from features.qa.fakes import BODY
    from mailmgr.features.qa.settings import Limits, save_limits

    def explore():
        return [
            response("explore", task="납품일을 확인", start_from=[1]),
            response("sh", command="cat mails/2026-11/m-000001.md"),
            response("report", quotes=[{"source": 2, "quote": BODY}], note="확인"),
        ]

    def submit():
        return [
            response("submit_answer", answer="납품은 11월 20일입니다 [1]", not_found=[]),
            {"parts": []},
            {"units": [{"n": 1, "supported": True}]},
        ]

    root = fake_cli(
        [
            *explore(),
            {
                "calls": [
                    called("ask_image", mail_id=1, question="색은?"),
                    called("semantic_search", query="납품"),
                    called("list_unreplied"),
                ]
            },
            "이미지 1: 파란색입니다",
            {"quotes": [{"source": 1, "quote": BODY}]},
            {"mails": [{"n": 1, "inquiry": True}]},
            *submit(),
            *explore(),
            *submit(),
            # 압축은 메인 모델 요약(A)을 먼저 쓴다.
            # 두 번 모두 도구 호출로 답하면 글 방식(qa_compact)으로 넘어간다.
            {"calls": [called("list_unreplied")]},
            {"calls": [called("list_unreplied")]},
            "이전 합성 대화 요약",
            *explore(),
            *submit(),
        ]
    )
    runner = make_runner(tmp_path, kind)
    try:
        cid, tid = runner.start(None, "납품일과 도면을 확인해 주세요")
        poll(lambda: not runner.busy())
        turn = runner.status(tid)
        assert turn["status"] == "done" and turn["outcome"] == "answered"
        assert turn["citations"][0]["mail_id"] == 1
        assert turn["tokens"]["input"] > 0

        _, followup = runner.start(cid, "납품일이 언제라고 했나요?")
        poll(lambda: not runner.busy())
        turn = runner.status(followup)
        assert turn["status"] == "done" and turn["citations"][0]["mail_id"] == 1
        assert "납품일과 도면을 확인해 주세요" in records(root)[10]["stdin"]

        # 입력 토큰이 설정한 한계에 닿으면 첫 메인 호출 전에 요약한다.
        old_turns = [
            dict(status="done", seq=1, question="예전 질문", answer_md="예전 답변 " * 2500),
            dict(status="done", seq=2, question="최근 질문", answer_md="최근 답변"),
        ]
        save_limits(runner.config, Limits(auto_compact_pct=50))
        compacted = runner.run_once("납품일?", old_turns)
        assert compacted.answer.citations[0].mail_id == 1
        calls = records(root)
        stages = [c["args"][c["args"].index("--model") + 1] for c in calls]
        index = stages.index("qa_compact")
        assert stages[index - 2 : index + 2] == ["qa_main", "qa_main", "qa_compact", "qa_main"]
        assert "[대화 압축 요청]" in calls[index - 2]["stdin"] and "예전 질문" in calls[index - 2]["stdin"]
        assert "예전 질문" in calls[index]["stdin"] and "최근 질문" in calls[index]["stdin"]
        assert "이전 합성 대화 요약" in calls[index + 1]["stdin"]
        assert {c["args"][c["args"].index("--model") + 1] for c in calls} == {*QA_STAGES, "qa_image"}
        assert len(calls[4]["image_files"]) == 1 and not Path(calls[4]["image_files"][0]).exists()
    finally:
        runner.close()


def test_external_fact_evaluation_uses_cli_without_object_schema(fake_cli, tmp_path):
    from mailmgr.app.qa import build_judge

    reply = {"items": [{"expected": "11월 20일", "present": True}], "correct": True}
    root = fake_cli([reply, reply])
    store = open_store(tmp_path / "data")
    try:
        judges = build_judge(store.data_dir, store.config, mode="external")
        assert judges.primary("납품일은?", ["11월 20일"], "11월 20일입니다")
        assert judges.backup is not None and judges.backup("납품일은?", ["11월 20일"], "11월 20일입니다")
        primary, backup = records(root)
        assert primary["args"][0] == "exec" and backup["args"][0] == "-p"
        assert primary["schema"] is None and backup["schema"] is None
    finally:
        store.close()


@pytest.mark.timing
@pytest.mark.parametrize("kind", [EndpointKind.CODEX_EXEC, EndpointKind.CLAUDE_CLI])
def test_qa_runner_stop_reaches_inflight_cli(fake_cli, tmp_path, kind):
    root = fake_cli([], "wait")
    runner = make_runner(tmp_path, kind)
    try:
        _, tid = runner.start(None, "합성 질문을 멈춰 주세요")
        poll(lambda: bool(records(root)))
        (record,) = records(root)
        started = monotonic()
        assert runner.stop(tid)
        poll(lambda: not runner.busy(), timeout=2)
        assert monotonic() - started < 2
        assert runner.status(tid)["status"] == "stopped"
        assert all(process_exited(record[key]) for key in ("pid", "child_pid"))
        assert not Path(record["work"]).parent.exists()
    finally:
        runner.close()
