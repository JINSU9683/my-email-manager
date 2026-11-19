"""CLI 호출 중에만 쓰는 이미지 파일과 프로세스 수명 관리."""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic
from typing import Any

from langchain_core.messages import BaseMessage

from mailmgr.core.llm.rate_limit import TestStopped

_IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
POLL_SECONDS = 0.05


class CliImages:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.files: list[tuple[str, Path]] = []

    def text(self, message: BaseMessage) -> str:
        if isinstance(message.content, str):
            return message.content
        parts: list[str] = []
        for block in message.content:
            if isinstance(block, str):
                parts.append(block)
            elif block.get("type") == "text" and isinstance(text := block.get("text"), str):
                parts.append(text)
            elif block.get("type") == "image_url":
                image = block.get("image_url")
                url = image.get("url") if isinstance(image, dict) else image
                parts.append(self._save(url))
        return "".join(parts)

    def _save(self, url: object) -> str:
        if not isinstance(url, str):
            raise ValueError("이미지 data URL 형식 오류")
        header, separator, data = url.partition(",")
        media = header.removeprefix("data:").removesuffix(";base64")
        if not separator or media not in _IMAGE_EXT or header != f"data:{media};base64":
            raise ValueError("이미지 data URL 형식 오류")
        index = len(self.files) + 1
        path = self.directory / f"image-{index}.{_IMAGE_EXT[media]}"
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise ValueError("이미지 data URL 형식 오류") from None
        if not raw:
            raise ValueError("빈 이미지")
        path.write_bytes(raw)
        self.files.append((media, path))
        return f"[이미지 {index}]"

    def stream_input(self, prompt: str) -> str:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for media, path in self.files:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media,
                        "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                    },
                }
            )
        event = {
            "type": "user",
            "message": {"role": "user", "content": content},
            "parent_tool_use_id": None,
            "session_id": "",
        }
        return json.dumps(event, ensure_ascii=False) + "\n"


def json_objects(lines: str) -> Iterator[dict[str, Any]]:
    for line in lines.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


@contextmanager
def _process_tree(
    command: list[str], cwd: Path, env: dict[str, str] | None
) -> Iterator[subprocess.Popen[bytes]]:
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        import win32con

        options["creationflags"] = win32con.CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    with subprocess.Popen(  # noqa: S603 - 셸 없이 어댑터가 만든 인자만 전달
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **options,
    ) as process:
        job = None
        try:
            if sys.platform == "win32":
                job = _start_windows_job(process.pid)
            yield process
        finally:
            if job is not None:
                job.Close()  # 루트와 자식이 같은 Job Object에 속한다.
            elif sys.platform == "win32":
                process.kill()  # Job 준비에 실패하면 아직 시작하지 않은 루트만 있다.
            else:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


def _start_windows_job(pid: int) -> Any:
    import ctypes

    import win32api
    import win32con
    import win32job

    job_api: Any = win32job
    api: Any = win32api
    job = job_api.CreateJobObject(None, "")
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        rights = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE | win32con.PROCESS_SUSPEND_RESUME
        process = api.OpenProcess(rights, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, process)
            # Popen은 주 스레드 핸들을 닫는다. Job 가입을 마친 프로세스를 통째로 재개한다.
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
            resume.argtypes = (ctypes.c_void_p,)
            resume.restype = ctypes.c_long
            if resume(int(process)) != 0:
                raise OSError("CLI 프로세스를 시작하지 못했습니다")
        finally:
            process.Close()
    except BaseException:
        job.Close()
        raise
    return job


def run_cli(
    command: list[str],
    *,
    input: str,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    deadline = monotonic() + timeout
    if cancelled is not None and cancelled():
        raise TestStopped("CLI 호출 중지")
    # Windows의 stdin 쓰기도 막힐 수 있다. 통신 스레드와 별개로 호출 스레드가 종료를 확인한다.
    with ThreadPoolExecutor(max_workers=1) as io, _process_tree(command, cwd, env) as process:
        result = io.submit(process.communicate, input.encode("utf-8"))
        while True:
            if cancelled is not None and cancelled():
                raise TestStopped("CLI 호출 중지")
            left = deadline - monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(command[0], timeout)
            try:
                out, err = result.result(timeout=min(POLL_SECONDS, left))
            except TimeoutError:
                continue
            return subprocess.CompletedProcess(
                [command[0]],
                process.returncode,
                out.decode("utf-8", "replace"),
                err.decode("utf-8", "replace"),
            )
