"""읽기·탐색의 문서 안 찾기(후보 10). grep처럼 줄 단위로 정규식을 찾는다. 외부 프로그램을 실행하지 않는다.

결과 덩어리는 원문의 붙은 구간(글자 위치 `lo:hi`)이라 그대로 인용할 수 있다.
"""

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import regex

# 대상 하나를 찾는 데 쓰는 시간(초). 넘으면 GrepError.
GREP_TIMEOUT_S = 0.5
# 전체 자료를 보는 글자 찾기는 최신 메일부터 이 시간만 쓴다.
GREP_SECONDS = 3.0
# 한 줄이 이보다 길면 맞은 자리 앞뒤 LONG_CONTEXT자만 보인다(표·한 줄 본문).
LONG_LINE = 600
LONG_CONTEXT = 300
MAX_CONTEXT_LINES = 10
MAX_COUNT = 50
DEFAULT_MAX_COUNT = 20
ONLY_MATCHING_CHARS = 200


class GrepError(ValueError):
    """사용자(모델)에게 그대로 돌려줄 수 있는 오류."""


_BRE_OPERATORS = "|(){}+?"
_POSIX_BRACKET_ITEM = re.compile(r"\[:[^:\]]+:\]|\[\.[^.\]]+\.\]|\[=[^=\]]+=\]")


def _bracket_end(pattern: str, start: int) -> int:
    index = start + 1
    if pattern[index : index + 1] == "^":
        index += 1
    if pattern[index : index + 1] == "]":
        index += 1
    while index < len(pattern):
        if pattern[index] == "]":
            return index + 1
        item = _POSIX_BRACKET_ITEM.match(pattern, index)
        index = item.end() if item else index + 1
    return len(pattern)


def basic_grep_pattern(pattern: str) -> str:
    """GNU BRE 표기를 공용 정규식 엔진의 표기로 옮긴다."""
    result: list[str] = []
    index = 0
    at_start = True
    after_caret = False
    while index < len(pattern):
        char = pattern[index]
        anchored_caret = False
        next_start = False
        if char == "[":
            end = _bracket_end(pattern, index)
            # GNU grep의 대괄호 식 안에서 역슬래시는 글자 그대로다.
            result.append(pattern[index:end].replace("\\", r"\\"))
            index = end
        elif char == "\\" and index + 1 < len(pattern):
            escaped = pattern[index + 1]
            if escaped in _BRE_OPERATORS:
                result.append(escaped)
                next_start = escaped in "(|"
            elif escaped == "<":
                result.append(r"(?<!\w)(?=\w)")
            elif escaped == ">":
                result.append(r"(?<=\w)(?!\w)")
            elif escaped in "bBwWsS123456789":
                result.append("\\" + escaped)
            else:
                result.append(re.escape(escaped))
            index += 2
        else:
            anchored_caret = char == "^" and at_start
            anchored_dollar = char == "$" and (
                index + 1 == len(pattern) or pattern[index + 1 : index + 3] in (r"\)", r"\|")
            )
            literal = (
                char in _BRE_OPERATORS
                or (char == "^" and not anchored_caret)
                or (char == "$" and not anchored_dollar)
                or (char == "*" and (at_start or after_caret))
            )
            result.append(re.escape(char) if literal else char)
            index += 1
        at_start, after_caret = next_start, anchored_caret
    return "".join(result)


@dataclass(frozen=True)
class GrepOptions:
    pattern: str
    fixed_strings: bool = False
    ignore_case: bool = False
    word: bool = False
    invert: bool = False
    before: int = 0
    after: int = 0
    max_count: int = DEFAULT_MAX_COUNT
    count: bool = False
    only_matching: bool = False

    def compile(self) -> regex.Pattern[str]:
        if not self.pattern:
            raise GrepError("찾을 식이 비었습니다")
        body = regex.escape(self.pattern) if self.fixed_strings else self.pattern
        if self.word:
            body = rf"(?<!\w)(?:{body})(?!\w)"
        flags = regex.VERSION0 | (regex.IGNORECASE if self.ignore_case else 0)
        try:
            return regex.compile(body, flags)
        except regex.error as exc:
            raise GrepError(f"정규식 오류: {exc}") from exc


@dataclass(frozen=True)
class Block:
    """맞은 줄과 문맥 줄이 붙은 원문 구간."""

    line: int  # 첫 줄 번호(1부터)
    lo: int
    hi: int
    matched_lines: tuple[int, ...]
    line_offset: int


@dataclass(frozen=True)
class GrepResult:
    total: int  # 맞은 줄 수(-v면 맞지 않은 줄 수). max_count와 상관없이 센다
    blocks: tuple[Block, ...] = ()
    only: tuple[tuple[int, str], ...] = ()  # -o: (줄 번호, 맞은 글)


def _lines(text: str) -> list[tuple[int, int]]:
    """줄마다 (시작, 줄바꿈을 뺀 끝) 글자 위치."""
    result = []
    start = 0
    for piece in text.splitlines(keepends=True):
        end = start + len(piece.rstrip("\r\n\x0b\x0c\x1c\x1d\x1e\x85  "))
        result.append((start, end))
        start += len(piece)
    if not result:
        result.append((0, 0))
    return result


def line_start(text: str, line: int) -> int | None:
    """줄 번호(1부터)의 시작 글자 위치. 없는 줄이면 None."""
    lines = _lines(text)
    return lines[line - 1][0] if 1 <= line <= len(lines) else None


def line_at(text: str, offset: int) -> int:
    """글자 위치가 든 줄 번호(1부터)."""
    line = 1
    for n, (lo, _) in enumerate(_lines(text), 1):
        if lo > offset:
            break
        line = n
    return line


def grep_text(
    text: str, options: GrepOptions, *, timeout: float = GREP_TIMEOUT_S, clamp_output: bool = True
) -> GrepResult:
    pattern = options.compile()
    deadline = time.monotonic() + timeout
    lines = _lines(text)
    max_count = max(1, min(options.max_count, MAX_COUNT) if clamp_output else options.max_count)
    hits: list[int] = []  # 보일 맞은 줄(0부터)
    spans: dict[int, tuple[int, int]] = {}  # 긴 줄에서 맞은 구간
    only: list[tuple[int, str]] = []
    total = 0
    try:
        for i, (lo, hi) in enumerate(lines):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            # 줄을 잘라 찾아야 ^·$·앞뒤 보기가 줄 기준으로 동작한다.
            found = list(pattern.finditer(text[lo:hi], timeout=left))
            # 빈 글자 맞음(`a*` 등)도 그 줄에서 맞은 것으로 본다(grep과 같음).
            if bool(found) == options.invert:
                continue
            total += 1
            if len(hits) >= max_count:
                continue
            hits.append(i)
            if found:
                spans[i] = (lo + found[0].start(), lo + found[-1].end())
                if options.only_matching:
                    only.extend((i + 1, m.group()[:ONLY_MATCHING_CHARS]) for m in found if m.group())
            if not clamp_output and len(hits) >= max_count:
                break
    except TimeoutError as exc:
        raise GrepError("정규식이 너무 오래 걸립니다. 더 단순한 식을 쓰세요") from exc
    if options.count or options.only_matching:
        return GrepResult(total, only=tuple(only))
    context_limit = MAX_CONTEXT_LINES if clamp_output else len(lines)
    before = max(0, min(options.before, context_limit))
    after = max(0, min(options.after, context_limit))
    ranges: dict[int, tuple[int, int]] = {}
    for i in hits:
        for j in range(max(0, i - before), min(len(lines), i + after + 1)):
            if not clamp_output and j % 128 == 0 and time.monotonic() >= deadline:
                raise GrepError("문맥을 묶는 데 시간 한도를 넘었습니다") from TimeoutError()
            lo, hi = lines[j]
            if hi - lo > LONG_LINE:
                if j == i:
                    start, end = spans.get(i, (lo, lo))
                    lo, hi = max(lo, start - LONG_CONTEXT), min(hi, max(end, start) + LONG_CONTEXT)
                elif j < i:
                    lo = hi - LONG_CONTEXT  # 맞은 줄에 가까운 끝쪽
                else:
                    hi = lo + LONG_CONTEXT
            old = ranges.get(j)
            ranges[j] = (min(lo, old[0]), max(hi, old[1])) if old else (lo, hi)
    blocks: list[Block] = []
    matched = set(hits)
    start = end = first = -1
    matched_lines: list[int] = []
    previous = -2
    for j in sorted(ranges):
        lo, hi = ranges[j]
        # 앞 덩어리와 줄바꿈만 사이에 두고 붙으면 합친다.
        if j != previous + 1 or end != lines[previous][1] or lo != lines[j][0]:
            if first >= 0:
                blocks.append(Block(first + 1, start, end, tuple(matched_lines), lines[first][0]))
            first, start, matched_lines = j, lo, []
        if j in matched:
            matched_lines.append(j + 1)
        end, previous = hi, j
    if first >= 0:
        blocks.append(Block(first + 1, start, end, tuple(matched_lines), lines[first][0]))
    return GrepResult(total, tuple(blocks))


def options_from_args(args: Mapping[str, Any]) -> GrepOptions:
    """도구 인자(grep 옵션 이름)를 GrepOptions로. 잘못된 줄 수는 ValueError, 식 길이는 GrepError."""

    def flag(key: str) -> bool:
        return args.get(key) is True

    def lines(key: str, default: int) -> int:
        value = args.get(key, default)
        if type(value) is not int or value < 0:
            raise ValueError("invalid_argument")
        return value

    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
        raise GrepError("찾을 식은 1~500자입니다")
    context = lines("context", 0)
    return GrepOptions(
        pattern,
        fixed_strings=flag("fixed_strings"),
        ignore_case=flag("ignore_case"),
        word=flag("word"),
        invert=flag("invert"),
        before=lines("before", context),
        after=lines("after", context),
        max_count=lines("max_count", 20) or 1,
        count=flag("count"),
        only_matching=flag("only_matching"),
    )
