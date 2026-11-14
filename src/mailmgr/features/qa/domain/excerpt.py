"""근거 문장은 원천 글에 있는 글자만 허용한다."""

import re
import unicodedata


def find_excerpt(source: str, excerpt: str) -> bool:
    """NFC·공백 정규화 뒤 8~300자의 조각을 겹치지 않는 순서로 찾는다."""

    def normalize(text: str) -> str:
        return "".join(unicodedata.normalize("NFC", text).split())

    quote = normalize(excerpt)
    if not 8 <= len(quote) <= 300:
        return False
    pieces = [piece for piece in re.split(r"…|\.{3}", quote) if piece]
    if not pieces:
        return False
    text, offset = normalize(source), 0
    for piece in pieces:
        found = text.find(piece, offset)
        if found < 0:
            return False
        offset = found + len(piece)
    return True
