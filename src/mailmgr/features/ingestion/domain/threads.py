"""스레드 복원 규칙(수집 설계 문서 "스레드 복원"). 입출력 없는 순수 함수다.

부모는 아래 순서로 처음 찾은 것이다.
1. Conversation Index 부모: 자기 인덱스에서 마지막 5바이트를 뺀 값과 같은 인덱스를 가진 메일
2. In-Reply-To의 메일
3. References를 뒤에서부터 보며 처음 찾은 메일
4. 같은 대화 키의 스레드가 있으면 그 뿌리 아래(`root`). 단, 인덱스가 머리 22바이트뿐인 메일(대화를 새로
   연 메일)은 부모 없이 같은 스레드의 또 다른 뿌리가 된다.
5. 새 스레드

대화 키는 Conversation Index 머리의 GUID(6~21번째 바이트)다. 머리 앞 6바이트는 예약 1바이트와 보낸 시각
5바이트라서, 같은 대화로 다시 연 메일(정기 보고의 매회 전달 등)은 시각만 다르고 GUID는 같다. Outlook도 이
GUID로 대화를 묶는다(MS-OXOMSG `PidTagConversationId`).
"""

from __future__ import annotations

import re

HEADER_HEX = 44  # Conversation Index 머리 22바이트
GUID_START_HEX = 12  # 머리의 예약 1바이트 + 시각 5바이트 다음
CHILD_HEX = 10  # 회신마다 붙는 5바이트

_MSGID_RE = re.compile(r"<[^<>\s]+>")


def conversation_key(index_hex: str | None) -> str | None:
    if not index_hex or len(index_hex) < HEADER_HEX:
        return None
    return index_hex[GUID_START_HEX:HEADER_HEX].lower()


def opens_conversation(index_hex: str | None) -> bool:
    """머리 22바이트뿐인 인덱스: 회신·전달이 아니라 대화를 (다시) 연 메일이다."""
    return bool(index_hex) and len(index_hex or "") == HEADER_HEX


def parent_index(index_hex: str | None) -> str | None:
    """Conversation Index 부모 키. 첫 메일(22바이트)은 부모가 없다."""
    if not index_hex or len(index_hex) <= HEADER_HEX:
        return None
    if (len(index_hex) - HEADER_HEX) % CHILD_HEX:
        return None
    return index_hex[:-CHILD_HEX].lower()


def references(header: str | None) -> list[str]:
    """References 머리의 Message-ID 목록(앞에서 뒤 순서)."""
    return _MSGID_RE.findall(header or "")
