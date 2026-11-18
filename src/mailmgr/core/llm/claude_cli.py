"""`claude -p` 경로: API 키 대신 Claude Code 로그인으로 Claude 모델을 부른다.

Claude Code는 도구를 쓸 수 있는 에이전트이므로 다음과 같이 가둔다(SECURITY.md).
- 내장 도구를 모두 끄고(`--tools ""`), MCP 서버를 불러오지 않는다(`--strict-mcp-config`).
- 사용자·프로젝트·로컬 설정(훅 포함)을 불러오지 않는다(`--setting-sources ""`). 로그인 정보는 그대로 쓴다.
- 기본 시스템 프롬프트(작업 폴더의 CLAUDE.md, 메모리, 도구 안내) 대신 단계의 시스템 프롬프트를 준다.
- 빈 임시 폴더를 작업 폴더로 쓰고, 세션 기록을 남기지 않는다(`--no-session-persistence`).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.messages.ai import InputTokenDetails, UsageMetadata
from langchain_core.outputs import ChatGeneration, ChatResult

from mailmgr.core.llm.codex import _SAFE_ARG, resolve_executable

# 시스템 메시지가 없을 때 쓰는 짧은 시스템 프롬프트. 기본 프롬프트(37만 토큰)를 쓰지 않게 늘 준다.
DEFAULT_SYSTEM_PROMPT = "Answer the user's message directly in plain text. Do not use tools."

# `claude --effort`가 받는 값(Claude Code 2.1 도움말).
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}

# Claude Code 안에서 앱을 띄웠을 때 자식 `claude`가 중첩 세션으로 동작하지 않게 뺀다.
_PARENT_SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def build_command(executable: str, model: str, effort: str | None, system_prompt: str) -> list[str]:
    if not _SAFE_ARG.match(model):
        raise ValueError(f"허용하지 않는 모델 이름 형식: {model!r}")
    if effort is not None and effort not in _EFFORTS:
        raise ValueError(f"허용하지 않는 effort: {effort!r}")
    if Path(executable).suffix.lower() in {".cmd", ".bat"}:
        # 시스템 프롬프트를 명령줄 인자로 넘긴다. cmd.exe를 거치면 줄바꿈·특수 문자가 명령으로 해석된다.
        raise ValueError(
            "claude_cli는 실행 파일(.exe)만 쓴다. Claude Code 기본 설치본의 claude.exe를 지정하세요"
        )
    cmd = [
        executable,
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--system-prompt",
        system_prompt,
        "--tools",
        "",
        "--strict-mcp-config",
        # 빈 값은 설정 원천 없음이다(Claude Code의 파서가 ""를 빈 목록으로 받는다).
        "--setting-sources",
        "",
        "--no-session-persistence",
    ]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def render_prompt(messages: Sequence[BaseMessage]) -> str:
    """시스템 메시지를 뺀 대화를 한 프롬프트로 합친다. 사용자 메시지 하나면 그 글만 보낸다."""
    rest = [m for m in messages if not isinstance(m, SystemMessage)]
    if len(rest) == 1 and isinstance(rest[0], HumanMessage):
        return rest[0].text
    parts = []
    for m in rest:
        role = "user" if isinstance(m, HumanMessage) else "assistant" if isinstance(m, AIMessage) else m.type
        parts.append(f"<{role}>\n{m.text}\n</{role}>")
    parts.append("Answer the last user message directly.")
    return "\n\n".join(parts)


def _usage(payload: dict[str, Any]) -> UsageMetadata | None:
    raw = payload.get("usage")
    if not isinstance(raw, dict):
        return None

    def count(key: str) -> int:
        value = raw.get(key)
        return value if isinstance(value, int) and value >= 0 else 0

    cache_read = count("cache_read_input_tokens")
    # langchain-anthropic과 같은 규약: 입력은 캐시 읽기·쓰기를 포함한 전체, 캐시 읽기는 따로 둔다.
    total_input = count("input_tokens") + count("cache_creation_input_tokens") + cache_read
    output = count("output_tokens")
    return UsageMetadata(
        input_tokens=total_input,
        output_tokens=output,
        total_tokens=total_input + output,
        input_token_details=InputTokenDetails(cache_read=cache_read),
    )


def parse_output(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    """`--output-format json`의 결과 한 개를 읽는다. 오류 결과·종료 코드 오류는 예외다."""
    payload: Any = None
    text = (stdout or "").strip()
    for candidate in (text, text.splitlines()[-1] if text else ""):
        try:
            payload = json.loads(candidate)
            break
        except ValueError:
            continue
    if returncode != 0 or not isinstance(payload, dict) or payload.get("is_error"):
        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("result") or payload.get("subtype") or "")
        detail = (detail or (stderr or stdout or "")).strip()[-500:]
        raise RuntimeError(f"claude -p 실패(종료 코드 {returncode}): {detail}")
    if not isinstance(payload.get("result"), str):
        raise RuntimeError("claude -p 응답에 result가 없다")
    return payload


class ChatClaudeCli(BaseChatModel):
    executable: str = "claude"
    model: str
    effort: str | None = None
    timeout: float = 600

    @property
    def _llm_type(self) -> str:
        return "claude-cli"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        system = "\n\n".join(m.text for m in messages if isinstance(m, SystemMessage)).strip()
        cmd = build_command(
            resolve_executable(self.executable), self.model, self.effort, system or DEFAULT_SYSTEM_PROMPT
        )
        env = {k: v for k, v in os.environ.items() if k not in _PARENT_SESSION_ENV}
        with tempfile.TemporaryDirectory(prefix="mailmgr-claude-") as workdir:
            proc = subprocess.run(  # noqa: S603  # 인자는 목록으로 넘기고 셸을 쓰지 않는다
                cmd,
                input=render_prompt(messages),  # 명령줄 길이 제한, 프로세스 목록 노출 방지
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
                cwd=workdir,
                env=env,
            )
        payload = parse_output(proc.returncode, proc.stdout, proc.stderr)
        metadata = {"stop_reason": payload["stop_reason"]} if payload.get("stop_reason") else {}
        message = AIMessage(
            payload["result"].strip(), usage_metadata=_usage(payload), response_metadata=metadata
        )
        return ChatResult(generations=[ChatGeneration(message=message)])
