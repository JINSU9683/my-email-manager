"""맺음 그림: 글자 서명 대신, 또는 서명과 함께 맺음 자리에 둔 그림(배너·로고)을 찾는다(외부 입출력 없음).

그림 서명만 쓰는 사람은 맺음말 뒤에 배너 그림 하나만 둔다. 서명 블록 규칙은 글자 서명 줄이 없어 이 그림을
서명으로 잡지 못한다. 같은 사람이 서로 다른 글의 여러 메일에서 같은 그림을 맺음 자리에 쓰면 서명 그림이다.
"""

import re

from mailmgr.features.ingestion.domain.quotes import similarity
from mailmgr.features.ingestion.domain.signatures import is_closing_line, is_images_only

IMAGE = re.compile(r"!\[[^\]\n]*\]\(img:([0-9a-f]{64})\)")
# 그림 앞 글의 유사도가 이보다 낮으면 서로 다른 글이다. 재송부·전달처럼 같은 글은 이보다 높다.
SAME_TEXT_SIMILARITY = 0.6


def _context(text: str) -> str:
    return " ".join(IMAGE.sub("", text).split())


def signoff_images(body_md: str, signature_md: str) -> dict[str, str]:
    """새 본문의 맺음 그림과 그 앞 글(그림 표시를 뺀 글).

    맺음 그림: 맺음말·맺음 서명 줄 바로 뒤(빈 줄·그림 줄만 사이에 둠)의 그림 줄에 있는 그림,
    또는 서명(`signature_md`) 안의 그림. 앞 글은 같은 그림을 쓴 다른 메일과 글이 다른지 보는 데 쓴다.
    """
    found: dict[str, str] = {}
    body_md = body_md.replace("\r\n", "\n")
    signature = signature_md.strip()
    if signature and body_md.rstrip().endswith(signature):
        before = _context(body_md.rstrip()[: -len(signature)])
        for digest in IMAGE.findall(signature):
            found.setdefault(digest, before)
    lines = body_md.split("\n")
    for i, line in enumerate(lines):
        if not is_images_only(line):
            continue
        j = i - 1
        while j >= 0 and (not lines[j].strip() or is_images_only(lines[j])):
            j -= 1
        if j >= 0 and is_closing_line(lines[j]):
            before = _context("\n".join(lines[: j + 1]))
            for digest in IMAGE.findall(line):
                found.setdefault(digest, before)
    return {d: c for d, c in found.items() if c}


def repeated_signoff(contexts: list[tuple[str, str]]) -> bool:
    """(보낸 사람, 앞 글) 목록에서 한 사람이 서로 다른 글의 두 메일 이상에 같은 맺음 그림을 썼는가."""
    seen: dict[str, list[str]] = {}
    for sender, text in contexts:
        texts = seen.setdefault(sender, [])
        if any(similarity(text, other) < SAME_TEXT_SIMILARITY for other in texts):
            return True
        texts.append(text)
    return False
