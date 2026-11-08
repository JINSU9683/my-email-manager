"""색인과 질의가 함께 쓰는 Kiwi 품사 필터."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from mailmgr.features.search.domain.rules import (
    MAIL_KEYWORD_POS,
    TokenCounter,
    attachment_keywords,
    attachment_prefix,
    keyword_tokens,
)

if TYPE_CHECKING:
    from kiwipiepy import Kiwi  # type: ignore[import-untyped]

# Kiwi의 불규칙 활용 표지(VV-I·VA-I)도 PoC-5와 같이 어간 품사로 남긴다.
KEEP = MAIL_KEYWORD_POS


class KiwiTokenizer:
    def __init__(self) -> None:
        self._kiwi: Kiwi | None = None

    def __call__(self, text: str) -> str:
        return " ".join(form for form, tag in self.analyze(text) if tag.startswith(KEEP))

    def analyze(self, text: str, *, attachment: bool = False) -> list[tuple[str, str]]:
        if not text:
            return []
        if self._kiwi is None:
            from kiwipiepy import Kiwi

            self._kiwi = Kiwi()
        return keyword_tokens(
            text,
            [(t.form, t.tag, t.start, t.start + t.len) for t in self._kiwi.tokenize(text)],
            attachment=attachment,
        )

    def file_keywords(self, text: str, description: str, count: TokenCounter) -> str:
        selected = attachment_keywords(self.analyze(attachment_prefix(text, count), attachment=True))
        return " ".join(dict.fromkeys([*selected, *self(description).split()]))


@lru_cache(maxsize=1)
def default_tokenizer() -> KiwiTokenizer:
    """색인과 조립 검증에서 같은 분석기를 지연 초기화해 재사용한다."""
    return KiwiTokenizer()
