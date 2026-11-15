"""첨부 이름 색인의 이름 규칙. 입출력·분석기 의존성 없음."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from mailmgr.features.search.domain.rules import TokenCounter, _prefix

FILENAME_TOKENS = 64
_SEPARATORS = re.compile(r"[_\-.]")
# 영숫자 덩어리는 하이픈으로 이어진 품번(HPM-1200S)까지 한 덩어리로 본다.
_CHUNKS = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?![A-Za-z0-9])")


def filename_key(name: str) -> str:
    """NFC·대소문자 무시·연속 공백 하나로 줄인 이름. 같은 키는 같은 이름 행이다."""
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def spaced_name(name: str) -> str:
    """`_`·`-`·`.`을 공백으로 바꿔 단어 경계를 드러낸 이름."""
    return " ".join(_SEPARATORS.sub(" ", unicodedata.normalize("NFC", name)).split())


def name_chunks(name: str) -> list[str]:
    """이름 속 영숫자 덩어리(`HPM-1200S`, `v2`, 날짜 숫자)를 원래 철자로 돌려준다."""
    return list(dict.fromkeys(m[0] for m in _CHUNKS.finditer(unicodedata.normalize("NFC", name))))


def filename_vector_text(name: str, count: TokenCounter) -> str:
    """벡터 입력 한 줄. 이름과 공백으로 바꾼 형태를 함께 두고 64토큰에서 자른다."""
    display = " ".join(unicodedata.normalize("NFC", name).split())
    text = f"첨부 파일 이름: {display} / {spaced_name(display)}"
    return _prefix(text, count, FILENAME_TOKENS)


def filename_input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
