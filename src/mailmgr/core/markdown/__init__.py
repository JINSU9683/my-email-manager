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


def _tab_cells(line: str) -> list[str] | None:
    """탭으로 칸을 나눈 표 줄의 칸들. 맨 앞 탭은 들여쓰기라 표 줄이 아니다."""
    text = line.rstrip()
    if not text or text[0].isspace() or "\t" not in text:
        return None
    return [c.strip() for c in text.split("\t")]


def tab_tables(text: str) -> str:
    """평문의 탭 표를 Markdown 표로 바꾼다.

    Outlook·Word는 HTML 표를 평문으로 바꿀 때 행을 한 줄로, 칸을 탭으로 잇는다. 칸 수가 같은
    탭 줄이 2줄 이상 이어지면 표로 보고, 앞뒤를 빈 줄로 떼어 Markdown 블록으로 만든다.
    """
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        cells = _tab_cells(lines[i])
        j = i + 1
        rows = [cells] if cells else []
        while cells and j < len(lines) and (nxt := _tab_cells(lines[j])) and len(nxt) == len(cells):
            rows.append(nxt)
            j += 1
        if len(rows) < 2:
            out.append(lines[i])
            i += 1
            continue
        if out and out[-1].strip():
            out.append("")
        out.append(md_table(rows))
        if j < len(lines) and lines[j].strip():
            out.append("")
        i = j
    return "\n".join(out)
