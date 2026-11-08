"""endpoint API 키 보관: Windows 자격 증명 관리자(SECURITY.md).

키는 평문 설정 파일, 메일 저장소, 로그에 남기지 않는다. DB에는 자격 증명 이름만 둔다.
"""

from __future__ import annotations

import os
import sys
from typing import Protocol

TARGET_PREFIX = "mailmgr:"


class CredentialStore(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, secret: str) -> None: ...
    def delete(self, name: str) -> None: ...


class MemoryCredentialStore:
    """테스트용."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self._data.get(name)

    def set(self, name: str, secret: str) -> None:
        self._data[name] = secret

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


class EnvCredentialStore:
    """개발 PC 연결 시험 전용: 자격 증명 이름을 환경 변수 이름으로 읽는다(SECURITY.md 예외)."""

    def get(self, name: str) -> str | None:
        value = os.environ.get(name, "").strip()
        return value or None

    def set(self, name: str, secret: str) -> None:
        raise NotImplementedError("환경 변수 키는 .env에서 관리한다")

    def delete(self, name: str) -> None:
        raise NotImplementedError("환경 변수 키는 .env에서 관리한다")


class WindowsCredentialStore:
    """Windows 자격 증명 관리자의 일반 자격 증명(대상 이름 `mailmgr:<이름>`)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Windows에서만 쓸 수 있다")

    def get(self, name: str) -> str | None:
        import pywintypes
        import win32cred

        try:
            cred = win32cred.CredRead(TARGET_PREFIX + name, win32cred.CRED_TYPE_GENERIC)
        except pywintypes.error as exc:
            if exc.winerror == 1168:  # ERROR_NOT_FOUND
                return None
            raise
        blob: bytes = cred["CredentialBlob"]
        return blob.decode("utf-16-le")

    def set(self, name: str, secret: str) -> None:
        import win32cred

        win32cred.CredWrite(
            {
                "Type": win32cred.CRED_TYPE_GENERIC,
                "TargetName": TARGET_PREFIX + name,
                "UserName": "mailmgr",
                "CredentialBlob": secret,
                "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            },
            0,
        )

    def delete(self, name: str) -> None:
        import pywintypes
        import win32cred

        try:
            win32cred.CredDelete(TARGET_PREFIX + name, win32cred.CRED_TYPE_GENERIC)
        except pywintypes.error as exc:
            if exc.winerror != 1168:
                raise
