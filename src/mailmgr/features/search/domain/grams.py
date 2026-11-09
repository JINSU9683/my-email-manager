"""색인과 질의가 공유하는 한글 복합명사 조각 규칙. 입출력·분석기 의존성 없음."""

from collections.abc import Sequence

NOUN_POS = frozenset({"NNG", "NNP"})


def noun_grams(word: str) -> list[str]:
    """세 글자 이상 한글 완성형 단어만 두 글자씩 겹쳐 자른다."""
    if len(word) < 3 or not all("가" <= char <= "힣" for char in word):
        return []
    return [word[index : index + 2] for index in range(len(word) - 1)]


def gram_field(tokens: Sequence[tuple[str, str]]) -> str:
    """메일의 모든 칸을 순서대로 받아 같은 명사를 한 번만 조각낸다."""
    words = dict.fromkeys(form for form, tag in tokens if tag in NOUN_POS)
    return " ".join(gram for word in words for gram in noun_grams(word))


def query_grams(tokens: Sequence[tuple[str, str, int, int]]) -> list[list[str]]:
    """같은 어절의 이어진 명사만 합친다. 위치는 원문 글자 시작·끝이다."""
    result: list[list[str]] = []
    word = ""
    previous_end = -1
    for form, tag, start, end in tokens:
        if tag not in NOUN_POS or start != previous_end:
            if grams := noun_grams(word):
                result.append(grams)
            word = ""
        if tag in NOUN_POS:
            word += form
        previous_end = end
    if grams := noun_grams(word):
        result.append(grams)
    return result


def gram_phrase(grams: Sequence[str]) -> str:
    """조각을 FTS5 구 리터럴로 감싼다. 사용자 글은 검색 문법이 되지 않는다."""
    return 'grams : "' + " ".join(grams).replace('"', '""') + '"'
