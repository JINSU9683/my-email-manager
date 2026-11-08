"""Markdown을 한 줄 평문으로 바꾸는 공용 순수 함수."""

import re


def plain_text(md: str) -> str:
    """규칙 요약용 한 줄 평문. 요약은 frontmatter `description`과 목차 표 칸에도 들어가므로
    Markdown 기호(이미지, 링크, 굵게, 제목, 목록, 표)를 떼고 줄바꿈은 공백 하나로 바꾼다."""
    lines = []
    for line in md.splitlines():
        line = line.strip()
        if re.fullmatch(r"\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?", line):
            continue  # 표 구분선
        if line.startswith("|"):
            line = " ".join(c.strip() for c in re.split(r"(?<!\\)\|", line.strip("|")) if c.strip())
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
        line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+)", "", line)
        line = re.sub(r"(\*\*|__|`)", "", line).replace("\\|", "|")
        if line:
            lines.append(line)
    return " ".join(" ".join(lines).split())
