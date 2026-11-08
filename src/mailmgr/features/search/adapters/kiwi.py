"""색인과 질의가 함께 쓰는 Kiwi 품사 필터."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kiwipiepy import Kiwi  # type: ignore[import-untyped]

# Kiwi의 불규칙 활용 표지(VV-I·VA-I)도 PoC-5와 같이 어간 품사로 남긴다.
KEEP = ("NN", "NR", "NP", "VV", "VA", "XR", "SL", "SN", "SH")


class KiwiTokenizer:
    def __init__(self) -> None:
        self._kiwi: Kiwi | None = None

    def __call__(self, text: str) -> str:
        if not text:
            return ""
        if self._kiwi is None:
            from kiwipiepy import Kiwi

            self._kiwi = Kiwi()
        return " ".join(t.form for t in self._kiwi.tokenize(text) if t.tag.startswith(KEEP))
