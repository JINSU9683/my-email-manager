"""`claude -p` 어댑터. 실제 `claude`는 실행하지 않고 `subprocess.run`을 가짜로 바꾼다."""

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from mailmgr.core.llm import (
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    StageConfig,
    default_chat_factory,
    load_endpoint,
    save_endpoint,
    save_stage,
)

OK = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": '{"items":[],"correct":true}',
    "stop_reason": "end_turn",
    "usage": {
        "input_tokens": 120,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 2000,
        "output_tokens": 15,
    },
}


@pytest.fixture
def fake_claude(monkeypatch, tmp_path):
    """명령·표준 입력·작업 폴더를 기록하고 정해 둔 출력을 돌려주는 가짜 subprocess.run."""
    from mailmgr.core.llm import claude_cli

    calls = []
    outputs = []

    def run(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        calls.append(dict(kwargs, cmd=cmd, cwd=cwd, listing=sorted(p.name for p in cwd.iterdir())))
        returncode, stdout, stderr = outputs.pop(0) if outputs else (0, json.dumps(OK), "")
        if isinstance(returncode, BaseException):
            raise returncode
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(claude_cli.subprocess, "run", run)
    exe = tmp_path / "bin" / "claude.exe"
    monkeypatch.setattr(claude_cli, "resolve_executable", lambda name: str(exe))
    return SimpleNamespace(calls=calls, outputs=outputs, exe=str(exe))


def test_claude_command_is_confined_and_uses_empty_temp_folder(fake_claude):
    from mailmgr.core.llm.claude_cli import ChatClaudeCli

    chat = ChatClaudeCli(executable="claude", model="claude-haiku-5-5", effort="low", timeout=120)
    reply = chat.invoke([SystemMessage("채점 규칙"), HumanMessage('{"question":"합성"}')])
    assert reply.text == '{"items":[],"correct":true}'
    call = fake_claude.calls[0]
    cmd = call["cmd"]
    assert cmd[0] == fake_claude.exe and "-p" in cmd

    def value(flag):
        return cmd[cmd.index(flag) + 1]

    assert value("--model") == "claude-haiku-5-5"
    assert value("--output-format") == "json"
    assert value("--system-prompt") == "채점 규칙"
    assert value("--tools") == ""
    assert value("--setting-sources") == ""
    assert value("--effort") == "low"
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    # 프롬프트는 명령줄이 아니라 표준 입력으로 간다. 시스템 메시지는 프롬프트에 섞지 않는다.
    assert '{"question":"합성"}' in call["input"] and "채점 규칙" not in call["input"]
    assert all('{"question"' not in part for part in cmd)
    # 작업 폴더는 빈 임시 폴더이고 호출 뒤 지워진다. 셸을 쓰지 않는다.
    assert call["listing"] == [] and not call["cwd"].exists()
    assert "mailmgr-claude-" in call["cwd"].name or "mailmgr-claude-" in call["cwd"].parent.name
    assert call["timeout"] == 120 and not call.get("shell")


def test_claude_default_system_prompt_and_no_effort(fake_claude):
    from mailmgr.core.llm.claude_cli import DEFAULT_SYSTEM_PROMPT, ChatClaudeCli

    ChatClaudeCli(model="claude-haiku-5-5").invoke([HumanMessage("pong?")])
    cmd = fake_claude.calls[0]["cmd"]
    assert DEFAULT_SYSTEM_PROMPT and cmd[cmd.index("--system-prompt") + 1] == DEFAULT_SYSTEM_PROMPT
    assert "--effort" not in cmd
    assert fake_claude.calls[0]["input"].strip() == "pong?"


def test_claude_does_not_inherit_parent_claude_session_marker(fake_claude, monkeypatch):
    from mailmgr.core.llm.claude_cli import ChatClaudeCli

    monkeypatch.setenv("CLAUDECODE", "1")
    ChatClaudeCli(model="claude-haiku-5-5").invoke([HumanMessage("pong?")])
    env = fake_claude.calls[0]["env"]
    assert "CLAUDECODE" not in env and env.get("PATH") == os.environ.get("PATH")


def test_claude_usage_becomes_tokens(fake_claude):
    from mailmgr.core.llm.claude_cli import ChatClaudeCli

    reply = ChatClaudeCli(model="claude-haiku-5-5").invoke([HumanMessage("pong?")])
    assert isinstance(reply, AIMessage)
    usage = reply.usage_metadata
    assert usage is not None
    # 입력은 캐시 읽기·캐시 쓰기를 포함한 전체, 캐시 읽기는 따로(langchain-anthropic과 같은 규약).
    assert usage["input_tokens"] == 120 + 30 + 2000
    assert usage["input_token_details"]["cache_read"] == 2000
    assert usage["output_tokens"] == 15
    assert usage["total_tokens"] == 120 + 30 + 2000 + 15


@pytest.mark.parametrize(
    "output",
    [
        (1, json.dumps({**OK, "is_error": True, "result": "usage limit"}), ""),
        (0, json.dumps({**OK, "is_error": True, "subtype": "error_max_turns"}), ""),
        (2, "", "login required"),
        (0, "JSON 아님", ""),
        (0, json.dumps({**OK, "result": None}), ""),
    ],
    ids=["exit-code-with-error-json", "is-error", "exit-code-stderr", "not-json", "no-result"],
)
def test_claude_errors_raise(fake_claude, output):
    from mailmgr.core.llm.claude_cli import ChatClaudeCli

    fake_claude.outputs.append(output)
    with pytest.raises(RuntimeError):
        ChatClaudeCli(model="claude-haiku-5-5").invoke([HumanMessage("pong?")])


def test_claude_timeout_propagates(fake_claude):
    from mailmgr.core.llm.claude_cli import ChatClaudeCli

    fake_claude.outputs.append((subprocess.TimeoutExpired("claude", 120), "", ""))
    with pytest.raises(subprocess.TimeoutExpired):
        ChatClaudeCli(model="claude-haiku-5-5", timeout=120).invoke([HumanMessage("pong?")])


def test_claude_rejects_unsafe_model_name_and_cmd_shim(tmp_path):
    from mailmgr.core.llm.claude_cli import build_command

    with pytest.raises(ValueError):
        build_command("claude.exe", "haiku & calc", None, "규칙")
    # npm 셸 스크립트(.cmd)는 cmd.exe를 거쳐 시스템 프롬프트의 줄바꿈·특수 문자가 깨지므로 받지 않는다.
    with pytest.raises(ValueError):
        build_command(str(tmp_path / "claude.cmd"), "claude-haiku-5-5", None, "규칙")
    with pytest.raises(ValueError):
        build_command("claude.exe", "claude-haiku-5-5", "extreme", "규칙")


def test_claude_factory_and_kind_round_trip(tmp_path):
    from mailmgr.app.assembly import open_store
    from mailmgr.core.llm.claude_cli import ChatClaudeCli
    from mailmgr.core.llm.codex import ChatCodexExec

    store = open_store(tmp_path / "data", tmp_path / "config")
    ep = Endpoint("claude-x", EndpointKind.CLAUDE_CLI, "claude", frozenset({DataClass.PUBLIC}))
    try:
        save_endpoint(store.config, ep)
        assert load_endpoint(store.config, "claude-x") == replace(ep, allowed=frozenset(DataClass))
    finally:
        store.close()
    model = default_chat_factory(
        ep, StageConfig("s", "claude-x", "claude-haiku-5-5", effort="high", timeout=120), None
    )
    assert isinstance(model, ChatClaudeCli)
    assert (model.executable, model.model, model.effort, model.timeout) == (
        "claude",
        "claude-haiku-5-5",
        "high",
        120,
    )
    # codex exec도 단계의 시간 제한을 받는다(채점 120초).
    codex = default_chat_factory(
        Endpoint("codex", EndpointKind.CODEX_EXEC, "codex"),
        StageConfig("s", "codex", "gpt-6-luna", effort="low", timeout=120),
        None,
    )
    assert isinstance(codex, ChatCodexExec) and codex.timeout == 120


def test_claude_cli_has_no_model_listing(tmp_path):
    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs")
    with pytest.raises(NotImplementedError):
        gateway.list_models(Endpoint("claude-code", EndpointKind.CLAUDE_CLI, "claude"))


def test_gateway_records_claude_tokens_in_ai_run(fake_claude, tmp_path):
    from mailmgr.app.assembly import open_store

    store = open_store(tmp_path / "data", tmp_path / "config")
    try:
        save_stage(
            store.config,
            StageConfig("qa_eval_judge_backup", "claude-code", "claude-haiku-5-5", timeout=120, retries=0),
        )
        gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", config=store.config)
        with store.batch() as conn:
            result = gateway.invoke(conn, "qa_eval_judge_backup", [HumanMessage("자료")], DataClass.PUBLIC)
        assert result.text == '{"items":[],"correct":true}'
        row = store.writer.execute(
            "SELECT endpoint,model,input_tokens,cached_input_tokens,output_tokens,status FROM ai_run"
        ).fetchone()
        assert tuple(row) == ("claude-code", "claude-haiku-5-5", 2150, 2000, 15, "done")
    finally:
        store.close()


def test_llm_test_cli_accepts_claude_cli_kind(monkeypatch, capsys):
    from mailmgr.app import cli

    seen = []

    def test_endpoint(self, ep, model, effort=None, **kwargs):
        seen.append((ep.kind, ep.base_url, model, effort))
        return True, 1.0, "pong"

    monkeypatch.setattr(LlmGateway, "test_endpoint", test_endpoint)
    with pytest.raises(SystemExit) as done:
        cli.main(["llm", "test", "--kind", "claude_cli", "--model", "claude-haiku-5-5"])
    assert done.value.code == 0
    assert seen == [(EndpointKind.CLAUDE_CLI, "claude", "claude-haiku-5-5", None)]
    assert "성공" in capsys.readouterr().out
