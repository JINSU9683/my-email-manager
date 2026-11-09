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
class State:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: int = 0
    skip: bool = False
    uc: int = 1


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
    rows: list[str] = []
    in_row = False
    fallback = 0

    def flush_table() -> None:
        if rows:
            output.append('<table border="1" cellspacing="0" cellpadding="3">' + "".join(rows) + "</table>")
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
                    if line:
                        flush_table()
                        output.append("<p>" + "".join(line) + "</p>")
                        line.clear()
                    in_row = True
                elif word == "cell":
                    cells.append("<td>" + "".join(line) + "</td>")
                    line.clear()
                elif word == "row":
                    if line:
                        cells.append("<td>" + "".join(line) + "</td>")
                        line.clear()
                    rows.append("<tr>" + "".join(cells) + "</tr>")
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
