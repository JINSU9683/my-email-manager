"""색인과 질의가 함께 쓰는 Kiwi 품사 필터."""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import TYPE_CHECKING

from mailmgr.features.search.domain.grams import GRAM_COLUMNS, NOUN_POS, gram_phrase, query_grams
from mailmgr.features.search.domain.rules import (
    ATTACHMENT_KEYWORD_POS,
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
        return keyword_tokens(text, self._analyze_positions(text), attachment=attachment)

    def _analyze_positions(self, text: str) -> list[tuple[str, str, int, int]]:
        if not text:
            return []
        if self._kiwi is None:
            from kiwipiepy import Kiwi

            self._kiwi = Kiwi()
        return [(t.form, t.tag, t.start, t.start + t.len) for t in self._kiwi.tokenize(text)]

    def gram_phrases(self, text: str, columns: Sequence[str] = GRAM_COLUMNS) -> list[str]:
        return [gram_phrase(grams, columns) for grams in query_grams(self._analyze_positions(text))]

    def file_keyword_tokens(self, text: str, description: str, count: TokenCounter) -> list[tuple[str, str]]:
        tokens = self.analyze(attachment_prefix(text, count), attachment=True)
        # 선정 순서와 품사를 함께 보존한다. 조각을 위해 잘린 문자열을 재분석하지 않는다.
        tags: dict[str, str] = {}
        for form, tag in tokens:
            if tag in ATTACHMENT_KEYWORD_POS and (form not in tags or tag in NOUN_POS):
                tags[form] = tag
        return [(form, tags[form]) for form in attachment_keywords(tokens)] + [
            (form, tag) for form, tag in self.analyze(description) if tag.startswith(KEEP)
        ]

    def file_keywords(self, text: str, description: str, count: TokenCounter) -> str:
        return " ".join(dict.fromkeys(form for form, _ in self.file_keyword_tokens(text, description, count)))


@lru_cache(maxsize=1)
def default_tokenizer() -> KiwiTokenizer:
    """색인과 조립 검증에서 같은 분석기를 지연 초기화해 재사용한다."""
    return KiwiTokenizer()
