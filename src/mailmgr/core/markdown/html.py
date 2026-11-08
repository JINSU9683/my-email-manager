"""HTML 표의 병합 격자·레이아웃 판정. 본문과 HTML 첨부가 같은 변환기를 쓴다."""

from __future__ import annotations

from bs4 import BeautifulSoup, Tag
from markdownify import MarkdownConverter

from . import md_table


def _span(cell: Tag, name: str, default: int = 1) -> int:
    try:
        return max(0, int(str(cell.get(name, str(default)))))
    except ValueError:
        return default


class TableConverter(MarkdownConverter):
    def process_tag(self, node: Tag, parent_tags: set[str] | None = None) -> str:
        if node.name != "table":
            # markdownify의 배포 stub에는 실제 존재하는 process_tag·process_element가 빠져 있다.
            result: str = super().process_tag(node, parent_tags=parent_tags)  # type: ignore[misc]
            return result
        rows = [r for r in node.find_all("tr") if r.find_parent("table") is node]
        cells = [r.find_all(["td", "th"], recursive=False) for r in rows]
        # 안쪽 표는 독립된 블록으로 변환한다. 바깥 td의 inline 문맥을 전달하지 않는다.
        if (
            node.find("table") is not None
            or max((sum(max(1, _span(c, "colspan")) for c in row) for row in cells), default=0) <= 1
        ):
            return "\n\n" + "\n\n".join(self._contents(c).strip() for row in cells for c in row) + "\n\n"

        grid: dict[tuple[int, int], str] = {}
        for y, row in enumerate(cells):
            x = 0
            for cell in row:
                while (y, x) in grid:
                    x += 1
                value = self._contents(cell).strip()
                height = _span(cell, "rowspan") or len(rows) - y
                width = max(1, _span(cell, "colspan"))
                for dy in range(min(height, len(rows) - y)):
                    for dx in range(width):
                        grid[y + dy, x + dx] = value
                x += width
        width = max((x for _, x in grid), default=-1) + 1
        return (
            "\n\n"
            + md_table([[grid.get((y, x), "") for x in range(width)] for y in range(len(rows))])
            + "\n\n"
        )

    def _contents(self, cell: Tag) -> str:
        return "".join(self.process_element(c, parent_tags=set()) for c in cell.children)  # type: ignore[attr-defined]


def markdown_of_html(html: str) -> str:
    """첨부용 HTML: 링크·이미지는 남기지 않고 본문과 같은 표 규칙을 적용한다."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    md: str = TableConverter(heading_style="ATX", strip=["a", "img"]).convert_soup(soup)
    return "\n".join(line.rstrip() for line in md.splitlines())
