"""본문·첨부가 함께 쓰는 Markdown 표 규칙(외부 입출력 없음)."""

from collections.abc import Sequence


def md_table(rows: Sequence[Sequence[str]]) -> str:
    """첫 행이 머리인 직사각형 표. 칸 안 줄바꿈·파이프를 정리한다."""
    if not rows or not (width := max(map(len, rows))):
        return ""
    lines = []
    for i, row in enumerate(rows):
        cells = [" ".join(v.split()).replace("|", "\\|") for v in row]
        cells += [""] * (width - len(cells))
        lines.append("| " + " | ".join(cells) + " |")
        if i == 0:
            lines.append("|" + "---|" * width)
    return "\n".join(lines)
