"""순수 RTF의 단락·표·기본 서식·그림만 HTML로 옮기는 제한된 변환기."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, replace

from striprtf.striprtf import rtf_to_text

RTF_TOKENS = re.compile(r"(?:\\'[0-9a-fA-F]{2})+|\\(?:[a-zA-Z]+-?\d* ?|[^a-zA-Z])|[{}]|[^\\{}]+")
CONTROL = re.compile(r"\\([a-zA-Z]+)(-?\d*) ?")
DESTINATIONS = {
    "fonttbl",
    "colortbl",
    "stylesheet",
    "info",
    "header",
    "footer",
    "fldinst",
    "object",
    "generator",
}


@dataclass
class CellDef:
    right: int  # \cellx 오른쪽 경계(twip)
    merge: str = ""  # "h_first"·"h_next"·"v_first"·"v_next" 또는 ""


@dataclass
class State:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: int = 0
    skip: bool = False
    uc: int = 1


MERGE_WORDS = {"clmgf": "h_first", "clmrg": "h_next", "clvmgf": "v_first", "clvmrg": "v_next"}


def table_html(rows: list[tuple[list[CellDef], list[str]]]) -> str:
    r"""병합 셀을 colspan·rowspan으로 옮긴다.

    가로 병합은 \clmgf/\clmrg 표시나 넓은 칸(다른 행보다 적은 \cellx)으로 온다.
    칸 경계를 표 전체의 \cellx 값으로 모아 칸이 덮는 열 수를 센다. 세로 병합은 같은
    왼쪽 경계의 \clvmgf 칸에 \clvmrg 칸 수만큼 rowspan을 더한다.
    """
    bounds = sorted({d.right for defs, _ in rows for d in defs})
    out: list[str] = []
    grid: list[list[dict[str, object]]] = []
    open_cells: dict[int, dict[str, object]] = {}
    for defs, cells in rows:
        row: list[dict[str, object]] = []
        left = 0
        for index, content in enumerate(cells):
            cell_def = defs[index] if index < len(defs) else None
            right = cell_def.right if cell_def else left
            span = max(1, sum(1 for b in bounds if left < b <= right)) if cell_def else 1
            merge = cell_def.merge if cell_def else ""
            if merge == "h_next" and row:
                row[-1]["colspan"] = int(row[-1]["colspan"]) + span  # type: ignore[call-overload]
                row[-1]["content"] = str(row[-1]["content"]) + content
            elif merge == "v_next" and left in open_cells:
                target = open_cells[left]
                target["rowspan"] = int(target["rowspan"]) + 1  # type: ignore[call-overload]
            else:
                cell: dict[str, object] = {"content": content, "colspan": span, "rowspan": 1}
                row.append(cell)
                if merge == "v_first":
                    open_cells[left] = cell
                else:
                    open_cells.pop(left, None)
            left = right
        grid.append(row)
    for row in grid:
        tds = []
        for cell in row:
            attrs = "".join(
                f' {name}="{cell[name]}"'
                for name in ("colspan", "rowspan")
                if int(cell[name]) > 1  # type: ignore[call-overload]
            )
            tds.append(f"<td{attrs}>{cell['content']}</td>")
        out.append("<tr>" + "".join(tds) + "</tr>")
    return '<table border="1" cellspacing="0" cellpadding="3">' + "".join(out) + "</table>"


def rtf_html(rtf: str, charset: str, pictures: dict[int, str]) -> str:
    colors: list[str] = [""]
    color_table = re.search(r"\{\\colortbl(.*?)\}", rtf, re.S)
    if color_table:
        colors = []
        for item in color_table[1].split(";"):
            rgb = [re.search(rf"\\{name}(\d+)", item) for name in ("red", "green", "blue")]
            colors.append("#" + "".join(f"{min(255, int(m[1])):02x}" for m in rgb if m) if all(rgb) else "")
    # 그림 그룹을 하나의 원자적 토큰으로 바꿔 원래 위치와 순서를 유지한다.
    pict_index = 0
    at = 0
    while (start := rtf.find(r"{\pict", at)) >= 0:
        depth, end = 1, start + 1
        while end < len(rtf) and depth:
            if rtf[end] == "\\":
                end += 2
                continue
            depth += (rtf[end] == "{") - (rtf[end] == "}")
            end += 1
        group = rtf[start:end]
        supported = "\\pngblip" in group or "\\jpegblip" in group
        marker = f"\u2063PICT{pict_index}\u2063" if supported else ""
        if supported:
            pict_index += 1
        rtf = rtf[:start] + marker + rtf[end:]
        at = start + len(marker)

    state = State()
    stack: list[State] = []
    output: list[str] = []
    line: list[str] = []
    cells: list[str] = []
    rows: list[tuple[list[CellDef], list[str]]] = []
    defs: list[CellDef] = []
    pending_merge = ""
    in_row = False
    fallback = 0

    def flush_table() -> None:
        if rows:
            output.append(table_html(rows))
            rows.clear()

    def emit(value: str) -> None:
        if not value:
            return
        styles = []
        if state.bold:
            styles.append("font-weight:bold")
        if state.italic:
            styles.append("font-style:italic")
        if state.underline:
            styles.append("text-decoration:underline")
        if 0 <= state.color < len(colors) and colors[state.color]:
            styles.append("color:" + colors[state.color])
        line.append('<span style="' + ";".join(styles) + '">' + value + "</span>" if styles else value)

    for match in RTF_TOKENS.finditer(rtf):
        piece = match[0]
        if piece == "{":
            stack.append(replace(state))
        elif piece == "}":
            state = stack.pop() if stack else State()
        elif piece.startswith("\\"):
            control = CONTROL.fullmatch(piece)
            if control:
                word, number = control[1], control[2]
                number_value = int(number) if number else 1
                if word in DESTINATIONS:
                    state.skip = True
                if state.skip:
                    continue
                if word in {"b", "i", "ul"}:
                    setattr(state, {"b": "bold", "i": "italic", "ul": "underline"}[word], number_value != 0)
                elif word == "ulnone":
                    state.underline = False
                elif word == "cf":
                    state.color = number_value
                elif word == "plain":
                    state.bold = state.italic = state.underline = False
                    state.color = 0
                elif word == "uc":
                    state.uc = number_value
                elif word == "u":
                    emit(html.escape(chr(number_value if number_value >= 0 else number_value + 65536)))
                    fallback = state.uc
                elif word == "trowd":
                    if line and not in_row:
                        flush_table()
                        output.append("<p>" + "".join(line) + "</p>")
                        line.clear()
                    in_row = True
                    defs, pending_merge = [], ""
                elif word in MERGE_WORDS:
                    pending_merge = MERGE_WORDS[word]
                elif word == "cellx":
                    defs.append(CellDef(int(number or 0), pending_merge))
                    pending_merge = ""
                elif word == "cell":
                    cells.append("".join(line))
                    line.clear()
                elif word == "row":
                    if line:
                        cells.append("".join(line))
                        line.clear()
                    rows.append((list(defs), list(cells)))
                    cells.clear()
                    in_row = False
                elif word in {"par", "line"}:
                    if in_row or word == "line":
                        line.append("<br>")
                    else:
                        flush_table()
                        output.append("<p>" + "".join(line) + "</p>")
                        line.clear()
                elif word == "tab":
                    emit("&emsp;")
                elif word in {"emdash", "endash", "bullet"}:
                    emit({"emdash": "—", "endash": "–", "bullet": "•"}[word])
            elif not state.skip:
                if piece == r"\*":
                    state.skip = True
                elif piece.startswith("\\'"):
                    # 연속 cp949 바이트는 아래 별도 묶음 경로에서 처리한다.
                    if fallback:
                        fallback -= 1
                    else:
                        emit(
                            html.escape(
                                rtf_to_text(  # type: ignore[no-untyped-call]
                                    "{\\rtf1\\ansi " + piece + "}", encoding=charset, errors="replace"
                                )
                            )
                        )
                else:
                    emit(html.escape({r"\~": "\u00a0", r"\_": "‑"}.get(piece, piece[1:])))
        elif not state.skip:
            piece = piece.replace("\r", "").replace("\n", "")
            if fallback:
                skip = min(fallback, len(piece))
                piece, fallback = piece[skip:], fallback - skip
            value = html.escape(piece)
            value = re.sub(
                "\u2063PICT(\\d+)\u2063",
                lambda m: f'<img src="{pictures.get(int(m[1]), "")}" alt="본문 그림">',
                value,
            )
            emit(value)
    flush_table()
    if line:
        output.append("<p>" + "".join(line) + "</p>")
    return "".join(output)
