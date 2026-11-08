"""`codex exec` 경로: API 키 대신 Codex CLI 로그인으로 OpenAI 모델을 부른다.

Codex는 명령을 실행할 수 있는 에이전트이므로 다음과 같이 가둔다(SECURITY.md).
- 읽기 전용 샌드박스, 빈 임시 폴더를 작업 폴더로 쓴다.
- 사용자 설정·규칙을 불러오지 않는다(MCP 서버 등이 붙지 않게). 로그인 정보는 그대로 쓴다.
- 세션 기록을 남기지 않는다.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult

# Codex의 model_reasoning_effort 값. `max`는 받지 않으므로 가장 높은 값으로 바꾼다.
_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}


# npm 설치본은 `codex.cmd`라 cmd.exe를 거친다. 명령줄에 들어가는 값은 이 형식만 허용한다.
_SAFE_ARG = re.compile(r"^[A-Za-z0-9._:/-]+$")


def resolve_executable(name: str) -> str:
    """실행 파일 경로를 찾는다. Windows에서는 확장자 없는 npm 셸 스크립트를 건너뛴다."""
    if sys.platform == "win32" and not Path(name).suffix:
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which(name + ext)
            if found:
                return found
    found = shutil.which(name)
    if found is None:
        raise FileNotFoundError(f"실행 파일을 찾지 못했다: {name}")
    return found


def render_prompt(messages: Sequence[BaseMessage]) -> str:
    """대화 메시지를 한 프롬프트로 합친다. 역할을 태그로 구분한다."""
    parts: list[str] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            role = "system"
        elif isinstance(m, HumanMessage):
            role = "user"
        elif isinstance(m, AIMessage):
            role = "assistant"
        else:
            role = m.type
        parts.append(f"<{role}>\n{m.text}\n</{role}>")
    parts.append("Answer the last user message directly. Do not run commands or read files.")
    return "\n\n".join(parts)


def build_command(
    executable: str, model: str, effort: str | None, workdir: Path, out_file: Path
) -> list[str]:
    if not _SAFE_ARG.match(model):
        raise ValueError(f"허용하지 않는 모델 이름 형식: {model!r}")
    cmd = [
        executable,
        "exec",
        "--model",
        model,
        "--sandbox",
        "read-only",
        "--cd",
        str(workdir),
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--color",
        "never",
        "--output-last-message",
        str(out_file),
    ]
    if effort:
        cmd += ["--config", f'model_reasoning_effort="{_EFFORT[effort]}"']
    cmd.append("-")  # 프롬프트는 표준 입력으로 넘긴다(명령줄 길이 제한, 프로세스 목록 노출 방지)
    return cmd


class ChatCodexExec(BaseChatModel):
    executable: str = "codex"
    model: str
    effort: str | None = None
    timeout: float = 600

    @property
    def _llm_type(self) -> str:
        return "codex-exec"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        exe = resolve_executable(self.executable)
        with tempfile.TemporaryDirectory(prefix="mailmgr-codex-") as tmp:
            workdir = Path(tmp) / "work"
            workdir.mkdir()
            out_file = Path(tmp) / "last.txt"
            proc = subprocess.run(  # noqa: S603  # 인자는 목록으로 넘기고 셸을 쓰지 않는다
                build_command(exe, self.model, self.effort, workdir, out_file),
                input=render_prompt(messages),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or proc.stdout).strip()[-500:]
                raise RuntimeError(f"codex exec 실패(종료 코드 {proc.returncode}): {tail}")
            text = out_file.read_text(encoding="utf-8").strip() if out_file.exists() else ""
        return ChatResult(generations=[ChatGeneration(message=AIMessage(text))])
