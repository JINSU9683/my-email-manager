"""답변 평가의 문자열 비교와 판정 JSON 공통 형식."""

import json
import re

CITATION_LINK = re.compile(r"\[\d+\]\(#cite-[^)]*\)")


def normalize(text: str) -> str:
    """출처 링크·강조 표시·숫자 천 단위 쉼표·공백·대소문자 차이만 무시한다."""
    text = CITATION_LINK.sub("", text)
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    return re.sub(r"\s+", "", text).casefold()


def strip_citations(text: str) -> str:
    """판정 입력용으로 조립된 출처 링크와 장부 표기 근거 번호를 뺀다."""
    return re.sub(r"\[\d+(?:\s*,\s*\d+)*\]", "", CITATION_LINK.sub("", text)).strip()


def judge_json(text: str) -> object:
    # 일부 채점 모델이 붙이는 코드 블록만 벗긴다.
    fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n?\s*```\s*", text, re.DOTALL)
    return json.loads(fenced.group(1) if fenced else text)
