"""주소록의 서명 처리. 가져오기·해석·검색·질문이 함께 쓰는 순수 함수다.

서명 원문에서 기관·부서·직함 줄을 고르고(규칙), 남의 서명을 가려내고, 서명들의 칸을 칸마다 합친다.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, fields

_PHONE = re.compile(r"\d{2,4}-\d{3,4}-\d{4}")
# 서명 블록에 섞여 들어온 맺음 문장(…니다., …요.)과 인사·안내 문구.
_SENTENCE = re.compile(r"(니다|세요|어요|해요)[.!?]?$|[다요][.!?]$")
_NOT_SIGNATURE = ("감사", "this message", "www.", "http")
_MARKUP = re.compile(r"[*_`#>]+")
SIGNATURE_LINE_CHARS = 60
# "김도윤 드림", "이수연 책임 올림" 같은 맺음 줄. 첫 낱말이 보낸 사람 이름이다.
_CLOSING = re.compile(r"^(\S+)(?:\s+\S+)?\s*(드림|올림|배상)\.?$")
_PIECE = re.compile(r"\s+[/|]\s+|\s*\|\s*")
_ORG_MARKS = ("㈜", "(주)", "주식회사", "Co.", "Inc", "Ltd", "Corp")
_ORG_PREFIX = ("주식회사", "(주)", "㈜")  # 낱말 하나로 따로 쓰이면 뒤 낱말과 묶는다
_ORG_SUFFIX = ("Co.", "Co.,", "Co.,Ltd.", "Inc.", "Inc", "Ltd.", "Ltd", "Corp.", "Corp")  # 앞 낱말과 묶는다
_DEPT = re.compile(r"(팀|실|파트|본부|센터|그룹|사업부|Team|Dept\.?|Division)$")
TITLES = frozenset(
    {
        "사원", "주임", "대리", "과장", "차장", "부장", "책임", "선임", "수석", "연구원", "책임연구원",
        "선임연구원", "수석연구원", "주임연구원", "전임연구원", "책임매니저", "선임매니저", "매니저", "팀장",
        "실장", "파트장", "그룹장", "본부장", "센터장", "상무", "전무", "이사", "대표", "대표이사", "프로",
        "Manager", "Engineer", "Director", "Leader", "Researcher",
    }
)  # fmt: skip


@dataclass(frozen=True)
class SignatureFields:
    org: str = ""
    dept: str = ""
    title: str = ""


FIELD_NAMES = tuple(f.name for f in fields(SignatureFields))


def is_department(word: str) -> bool:
    """부서·조직 이름처럼 끝나는 낱말(PE팀, 파워트레인개발실).

    배포 목록 이름("PE팀 전체")을 사람 이름으로 보지 않을 때 쓴다.
    """
    return bool(_DEPT.search(word))


def signature_hash(signature: str) -> str:
    """앞뒤·줄마다의 공백만 다른 서명은 같은 해시다."""
    text = "\n".join(line.strip() for line in signature.strip().splitlines())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def signature_lines(signature: str, names: Sequence[str]) -> list[str]:
    """서명에서 부서·직함·기관 줄만 남긴다. 이미지·전화·주소 줄, `--`, 이름과 '드림'은 뺀다."""
    kept: list[str] = []
    drop = {name for name in names if name} | {"드림"}
    for raw in signature.splitlines():
        line = raw.strip()
        if not line or line.startswith("![") or "@" in line or _PHONE.search(line) or set(line) <= {"-", " "}:
            continue
        line = _MARKUP.sub("", line)
        lowered = line.casefold()
        if (
            len(line) > SIGNATURE_LINE_CHARS
            or _SENTENCE.search(line)
            or any(w in lowered for w in _NOT_SIGNATURE)
        ):
            continue
        # 이름은 낱말 그대로일 때만 뺀다(한 글자 이름이 다른 낱말을 깎지 않게).
        line = " ".join(word for word in line.split() if word not in drop)
        if line and line not in kept:
            kept.append(line)
    return kept


def is_own_signature(signature: str, names: Sequence[str]) -> bool:
    """맺음 줄("○○ 드림")의 이름이 보낸 사람 이름과 다르면 남의 서명(전달·인용된 본문 끝)이다."""
    firsts = {name.split()[0] for name in names if name and name.split()}
    if not firsts:
        return True
    for raw in signature.splitlines():
        match = _CLOSING.match(_MARKUP.sub("", raw).strip())
        if match and match[1] not in firsts:
            return False
    return True


def _org_words(words: list[str]) -> tuple[str, set[int]]:
    used: set[int] = set()
    for i, word in enumerate(words):
        if not any(mark in word for mark in _ORG_MARKS):
            continue
        used.add(i)
        if word in _ORG_PREFIX and i + 1 < len(words):
            used.add(i + 1)
        elif word in _ORG_SUFFIX and i > 0:
            used.add(i - 1)
    return " ".join(words[i] for i in sorted(used)), used


def split_signature_rule(signature: str, names: Sequence[str]) -> SignatureFields:
    """규칙으로 칸을 나눈다. 칸마다 처음 찾은 값을 쓰고, 모르는 줄(이름·주소·지명)은 버린다."""
    found = {"org": "", "dept": "", "title": ""}
    for line in signature_lines(signature, names):
        for piece in _PIECE.split(line):
            words = piece.split()
            org, used = _org_words(words)
            titles = [w for i, w in enumerate(words) if i not in used and w in TITLES]
            rest = [w for i, w in enumerate(words) if i not in used and w not in TITLES]
            if org and not found["org"]:
                found["org"] = org
            if titles and not found["title"]:
                found["title"] = " ".join(titles)
            if rest and _DEPT.search(rest[-1]) and not found["dept"]:
                found["dept"] = " ".join(rest)
    return SignatureFields(**found)


def merge_fields(
    entries: Sequence[tuple[SignatureFields, str | None, int]],
) -> tuple[SignatureFields, dict[str, int]]:
    """칸마다 비지 않은 값 중 가장 늦게 쓴 서명의 값과 그 메일 번호.

    시각이 없는 서명은 가장 오래된 것으로 본다.
    """
    ordered = sorted(entries, key=lambda e: (e[1] or "", e[2]), reverse=True)
    values: dict[str, str] = {}
    evidence: dict[str, int] = {}
    for entry, _, mail_id in ordered:
        for name in FIELD_NAMES:
            value = getattr(entry, name)
            if value and name not in values:
                values[name] = value
                evidence[name] = mail_id
    return SignatureFields(**values), evidence
