"""읽기 전용 가상 셸의 문법과 줄 단위 실행."""

import fnmatch
import getopt
import re
import shlex
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Protocol

from mailmgr.features.qa.domain.text_grep import (
    GREP_SECONDS,
    GREP_TIMEOUT_S,
    GrepError,
    GrepOptions,
    grep_text,
)

SUPPORTED = "ls·find·grep·cat·head·tail·sed -n·wc·sort·uniq 및 파이프"
COMMAND_CHARS = 10_000
_REGEX_SYNTAX = re.compile(
    r"\\(?:[pPN]\{[^}]*\}|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|\w)"
    r"|\[(?:\\.|[^\]\\])*\]|\{\d+(?:,\d*)?\}|\(\?[aiLmsuxfwV01-]+[:)]"
)
_WORD = re.compile(r"[^\W_]+(?:[-_][^\W_]+)*")
_EXPANSION = re.compile(r"\$[({a-zA-Z0-9_?!#@*$-]")
_SED = re.compile(r"([1-9][0-9]{0,8})(?:,([1-9][0-9]{0,8}))?p")


class ShellError(ValueError):
    """모델에게 표시할 가상 셸 오류."""


@dataclass(frozen=True)
class Entry:
    path: str
    title: str = ""
    directory: bool = False
    mail_id: int | None = None
    target: str | None = None


@dataclass(frozen=True)
class Line:
    text: str
    path: str = ""
    number: int = 0
    source: str | None = None
    numbered: bool = False
    mail_id: int | None = None


class Tree(Protocol):
    def entries(
        self, roots: Sequence[str], *, recursive: bool | None, check: Callable[[], None]
    ) -> Iterable[Entry]: ...

    def read(self, entry: Entry, *, describe: bool) -> Sequence[Line]: ...


@dataclass(frozen=True)
class Command:
    name: str
    options: tuple[tuple[str, str], ...]
    args: tuple[str, ...]

    def values(self, flag: str) -> tuple[str, ...]:
        return tuple(value for key, value in self.options if key == flag)

    def has(self, flag: str) -> bool:
        return any(key == flag for key, _ in self.options)


@dataclass(frozen=True)
class Search:
    patterns: tuple[str, ...]
    paths: tuple[str, ...]
    flags: frozenset[str]
    include: tuple[str, ...]
    before: int
    after: int
    maximum: int | None

    def render(self) -> str:
        flags = "".join(flag for flag in "rinlcowFv" if flag in self.flags)
        parts = ["grep", *([f"-{flags}"] if flags else [])]
        for opt, value in (("-B", self.before), ("-A", self.after), ("-m", self.maximum)):
            if value is not None and (value or opt == "-m"):
                parts.extend((opt, str(value)))
        for pattern in self.include:
            parts.append(f"--include={pattern}")
        if len(self.patterns) == 1 and not self.patterns[0].startswith("-"):
            parts.append(self.patterns[0])
        else:
            for pattern in self.patterns:
                parts.extend(("-e", pattern))
        if self.paths and any(path.startswith("-") for path in self.paths):
            parts.append("--")
        return shlex.join([*parts, *self.paths])

    def broaden(self) -> "Search | None":
        if self.include:
            return replace(self, include=())
        if self.paths and self.paths != (".",):
            return replace(self, paths=())
        if "i" not in self.flags:
            return replace(self, flags=self.flags | {"i"})
        text = " ".join(self.patterns)
        if "F" not in self.flags:
            text = _REGEX_SYNTAX.sub(" ", text)
        word = max(_WORD.findall(text), key=len, default="")
        return replace(self, patterns=(word,), flags=self.flags | {"F"}) if word and word != text else None


@dataclass(frozen=True)
class Scan:
    hits: int
    searched: dict[str, object]
    candidate: Search | None
    partial: bool = False


@dataclass(frozen=True)
class Output:
    lines: Sequence[Line]
    scan: Scan | None
    suggestion: str | None


def virtual_path(path: str) -> str:
    """운영체제 주소가 없는 OKF 기준 가상 주소."""
    relative = PurePosixPath(path)
    if (
        not path
        or relative.is_absolute()
        or any(char in path for char in "\\:\0")
        or any(part.casefold() in {"..", "ai", "files"} for part in relative.parts)
        or path.startswith("~")
    ):
        raise ShellError("okf 안의 상대 경로를 쓰세요")
    parts = relative.parts
    if parts and parts[0] == "okf":
        parts = parts[1:]
    return "/".join(parts) or "."


def matcher(pattern: str, *, insensitive: bool = False) -> Callable[[str], bool]:
    def normalize(text: str) -> str:
        return unicodedata.normalize("NFC", text.casefold() if insensitive else text)

    match = re.compile(fnmatch.translate(normalize(pattern).replace("[", "[[]"))).fullmatch
    return lambda text: match(normalize(text)) is not None


def path_matcher(pattern: str, *, insensitive: bool = False) -> Callable[[str], bool]:
    """별 하나는 경로 한 조각, **는 0개 이상의 조각을 맞춘다."""
    parts = pattern.split("/")
    matches = [matcher(part, insensitive=insensitive) for part in parts]

    def match(value: str) -> bool:
        reachable = {0}
        for part in value.split("/"):
            choices = set()
            for pos in range(len(parts)):
                if pos not in reachable:
                    continue
                if parts[pos] == "**":
                    reachable.add(pos + 1)
                    choices.add(pos)
                elif matches[pos](part):
                    choices.add(pos + 1)
            reachable = choices
            if not reachable:
                return False
        return any(all(part == "**" for part in parts[pos:]) for pos in reachable)

    return match


def _segments(text: str) -> list[list[str]]:
    # 파이프와 금지 문자를 따옴표 밖에서만 판별한 뒤 shlex로 인자를 해석한다.
    result = []
    quote = ""
    escaped = False
    start = 0
    for pos, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if char == quote:
            quote = ""
            continue
        if not quote and char in "'\"":
            quote = char
            continue
        if quote != "'" and (char == "\x60" or _EXPANSION.match(text, pos)):
            raise ShellError("명령 치환과 환경 변수는 쓸 수 없습니다")
        if not quote and char in "&;<>()":
            raise ShellError("파이프 외 셸 연산자는 쓸 수 없습니다")
        if not quote and char == "|":
            result.append(shlex.split(text[start:pos]))
            start = pos + 1
    return [*result, shlex.split(text[start:])]


def parse(text: object) -> tuple[Command, ...]:
    if not isinstance(text, str) or not 1 <= len(text) <= COMMAND_CHARS:
        raise ShellError(f"command에 1~{COMMAND_CHARS}자 명령을 문자열로 넣으세요")
    if any(char in text for char in "\r\n\0"):
        raise ShellError("command는 한 줄이어야 합니다")
    try:
        segments = _segments(text)
    except ShellError:
        raise
    except ValueError:
        raise ShellError("따옴표 또는 이스케이프를 확인하세요") from None
    commands = []
    simple = {
        "ls": "l",
        "cat": "",
        "head": "n:",
        "tail": "n:",
        "sed": "n",
        "wc": "l",
        "sort": "",
        "uniq": "c",
    }
    for words in segments:
        if not words:
            raise ShellError("파이프 양쪽에 명령이 필요합니다")
        name, *args = words
        if name == "find":
            commands.append(_parse_find(args))
            continue
        if name not in simple and name != "grep":
            raise ShellError("지원하지 않는 명령입니다")
        try:
            flags = "rRinlcowFEvm:A:B:C:e:"
            opts, values = getopt.gnu_getopt(
                args, flags if name == "grep" else simple[name], ["include="] if name == "grep" else []
            )
        except getopt.GetoptError:
            raise ShellError(f"{name}의 옵션을 확인하세요") from None
        command = Command(name, tuple(opts), tuple(values))
        commands.append(command)
    return tuple(commands)


def _parse_find(args: list[str]) -> Command:
    roots = args[:1] if args and not args[0].startswith("-") else []
    rest = args[len(roots) :]
    opts: list[tuple[str, str]] = []
    if len(rest) % 2:
        raise ShellError("find 조건에는 값이 필요합니다")
    for flag, value in zip(rest[::2], rest[1::2], strict=True):
        if flag not in {"-name", "-iname", "-path", "-type"} or (flag == "-type" and value not in {"f", "d"}):
            raise ShellError("find는 -name·-iname·-path·-type f 또는 d를 받습니다")
        opts.append((flag, value))
    return Command("find", tuple(opts), tuple(map(virtual_path, roots or ["."])))


def _integer(value: str, flag: str) -> int:
    if re.fullmatch(r"[0-9]{1,9}", value) is None:
        raise ShellError(f"{flag}에 0 이상의 줄 수를 넣으세요")
    return int(value)


def _search(command: Command) -> Search:
    patterns = command.values("-e") or command.args[:1]
    if not patterns or any(not 1 <= len(pattern) <= 500 for pattern in patterns):
        raise ShellError("grep에 1~500자 패턴을 넣으세요. 예 grep -ri '일정'")
    paths = tuple(dict.fromkeys(map(virtual_path, command.args if command.has("-e") else command.args[1:])))
    flags: set[str] = set()
    before = after = 0
    maximum = None
    for option, value in command.options:
        flag = option[1:]
        if flag in {"A", "B", "C"}:
            lines = _integer(value, option)
            if flag in {"B", "C"}:
                before = lines
            if flag in {"A", "C"}:
                after = lines
        elif flag == "m":
            maximum = _integer(value, option)
        elif flag in "rRinlcowFv":
            flags.add(flag.lower() if flag == "R" else flag)
    return Search(
        patterns,
        paths,
        frozenset(flags),
        command.values("--include"),
        before,
        after,
        maximum,
    )


def signature(commands: tuple[Command, ...]) -> tuple[Command | Search, ...]:
    result: list[Command | Search] = []
    for index, command in enumerate(commands):
        if command.name == "grep":
            search = _search(command)
            if index == 0 and search.paths == (".",):
                search = replace(search, paths=())
            result.append(replace(search, flags=search.flags - {"r"}))
        else:
            result.append(command)
    return tuple(result)


def _name_filter(flag: str, pattern: str) -> Callable[[Entry], bool]:
    if flag == "-type":
        return lambda entry: entry.directory == (pattern == "d")
    if flag == "-path":
        path_matches = path_matcher(pattern.removeprefix("./").removeprefix("okf/"))
        return lambda entry: path_matches(entry.path)
    matches = matcher(pattern, insensitive=flag == "-iname")
    if pattern.startswith("**/"):
        matches = matcher(pattern[3:], insensitive=flag == "-iname")
    return lambda entry: matches(PurePosixPath(entry.path).name) or bool(entry.title and matches(entry.title))


def _listing(command: Command, tree: Tree, check: Callable[[], None]) -> list[Line]:
    find = command.name == "find"
    accepts = [_name_filter(key, value) for key, value in command.options] if find else []
    roots = tuple(map(virtual_path, command.args)) or (".",)
    entries = tree.entries(roots, recursive=find, check=check)
    result = []
    for entry in entries:
        if all(test(entry) for test in accepts):
            path = entry.path + "/" if entry.directory and entry.path != "." else entry.path
            title = (
                "  " + " ".join(entry.title.split())[:300]
                if entry.title and (find or command.has("-l"))
                else ""
            )
            result.append(Line(path + title))
    return result


def _read(paths: Sequence[str], tree: Tree, check: Callable[[], None]) -> list[Line]:
    result: list[Line] = []
    found = False
    for entry in tree.entries(tuple(map(virtual_path, paths)), recursive=None, check=check):
        check()
        if entry.directory:
            raise ShellError("cat·head·tail·sed에는 파일 경로를 넣으세요")
        found = True
        result.extend(tree.read(entry, describe=True))
    if not found:
        raise ShellError("경로에 맞는 파일이 없습니다. ls 또는 find로 찾아보세요")
    return result


def _filter(
    command: Command, lines: Sequence[Line] | None, tree: Tree, check: Callable[[], None]
) -> Sequence[Line]:
    name = command.name
    args = command.args
    if name in {"cat", "head", "tail", "sed"}:
        if name == "sed":
            match = _SED.fullmatch(args[0]) if args else None
            if not command.has("-n") or match is None:
                raise ShellError("sed -n 'A,Bp' 경로 형식으로 읽으세요")
            start, end = int(match[1]), int(match[2] or match[1])
            args = args[1:]
        if args and (name == "cat" or len(args) == 1):
            lines = _read(args, tree, check)
        elif args or lines is None:
            raise ShellError(f"{name}에 파일 경로 또는 파이프 입력이 필요합니다")
        if name == "sed":
            return lines[start - 1 : end]
        if name in {"head", "tail"}:
            count = _integer((command.values("-n") or ("10",))[-1], "-n")
            return lines[:count] if name == "head" or not count else lines[-count:]
        return lines
    if args or lines is None:
        raise ShellError(f"{name}에는 파이프 입력이 필요합니다")
    if name == "wc":
        size_text = str(len(lines))
        if not command.has("-l"):
            words = sum(len(line.text.split()) for line in lines)
            size = sum(len(line.text.encode("utf-8")) + 1 for line in lines)
            size_text += f" {words} {size}"
        return [Line(size_text)]
    if name == "sort":
        return [Line(line.text) for line in sorted(lines, key=lambda line: line.text)]
    result: list[Line] = []
    previous: Line | None = None
    count = 0
    for line in lines:
        check()
        if previous is not None and previous.text != line.text:
            result.append(Line(f"{count} {previous.text}") if command.has("-c") else previous)
            count = 0
        previous = previous if count else line
        count += 1
    if previous is not None:
        result.append(Line(f"{count} {previous.text}") if command.has("-c") else previous)
    return result


def _grep_result(
    lines: Sequence[Line], search: Search, options: GrepOptions, timeout: float, label: str
) -> tuple[list[Line], int]:
    if search.maximum == 0 or not lines:
        return [], 0
    text = "\n".join(line.text for line in lines)
    options = replace(options, max_count=search.maximum if search.maximum is not None else len(lines))
    result = grep_text(text + "\n", options, timeout=timeout, clamp_output=False)
    hits = min(result.total, search.maximum) if search.maximum is not None else result.total
    if "l" in search.flags:
        return [Line(label or "(표준 입력)")] if hits else [], hits
    if "c" in search.flags:
        return [Line(f"{label}: {hits}" if label else str(hits))], hits
    if "o" in search.flags:
        out = []
        for number, value in result.only:
            line = lines[number - 1]
            prefix = f"{line.path}:{line.number}: " if "n" in search.flags and line.path else ""
            out.append(Line(prefix + value))
        return out, hits
    chosen = []
    for block in result.blocks:
        for index, value in enumerate(text[block.lo : block.hi].split("\n"), block.line - 1):
            chosen.append(replace(lines[index], text=value, numbered="n" in search.flags))
    return chosen, hits


def _grep(
    search: Search,
    lines: Sequence[Line] | None,
    tree: Tree,
    time_left: Callable[[], float],
    check: Callable[[], None],
) -> tuple[list[Line], Scan]:
    flags = search.flags
    pattern, *others = search.patterns
    fixed = "F" in flags
    if others:
        patterns = [re.escape(value) if fixed else value for value in search.patterns]
        pattern = "|".join(f"(?:{value})" for value in patterns)
        fixed = False
    options = GrepOptions(
        pattern,
        fixed_strings=fixed,
        ignore_case="i" in flags,
        word="w" in flags,
        invert="v" in flags,
        before=search.before,
        after=search.after,
        count=bool(flags & {"c", "l"}),
        only_matching="o" in flags and not flags & {"c", "l"},
    )
    options.compile()
    deadline = time.monotonic() + min(GREP_SECONDS, time_left())

    def remaining() -> float:
        check()
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return min(GREP_TIMEOUT_S, left)

    def check_search() -> None:
        remaining()

    mails: set[int] = set()
    targets = hits = 0
    latest_path = ""
    out: list[Line] = []
    partial = False
    use_stdin = lines is not None and not search.paths
    try:
        if lines is not None and not search.paths:
            out, hits = _grep_result(lines, search, options, remaining(), "")
            targets = len({line.path for line in lines}) if lines else 0
            mails = {line.mail_id for line in lines if line.mail_id is not None}
        else:
            accepts = [matcher(value) for value in search.include]
            entries = tree.entries(search.paths or (".",), recursive=True, check=check_search)
            for entry in entries:
                if entry.directory or (entry.target and search.paths in ((), (".",))):
                    continue
                if accepts and not any(test(PurePosixPath(entry.path).name) for test in accepts):
                    continue
                if entry.mail_id is not None and not latest_path:
                    latest_path = entry.path
                doc = tree.read(entry, describe=False)
                result, count = _grep_result(doc, search, options, remaining(), entry.path)
                out.extend(result)
                hits += count
                targets += 1
                if entry.mail_id is not None:
                    mails.add(entry.mail_id)
    except TimeoutError:
        partial = True
    except GrepError as exc:
        if not isinstance(exc.__cause__, TimeoutError):
            raise
        partial = True
    scope: dict[str, object] = {
        "targets": targets,
        "mails": len(mails),
        "paths": list(search.paths) or ["파이프" if use_stdin else "."],
    }
    if search.include:
        scope["include"] = list(search.include)
    candidate = None
    if partial and latest_path:
        folder = str(PurePosixPath(latest_path).parent)
        narrow = folder if search.paths != (folder,) else latest_path
        if search.paths != (narrow,):
            candidate = replace(search, paths=(narrow,))
    elif not hits and not partial:
        candidate = search.broaden()
    return out, Scan(hits, scope, candidate, partial)


def run(
    commands: tuple[Command, ...], tree: Tree, time_left: Callable[[], float], check: Callable[[], None]
) -> Output:
    lines: Sequence[Line] | None = None
    scan = None
    scan_index = 0
    for index, command in enumerate(commands):
        check()
        if command.name in {"ls", "find"}:
            lines = _listing(command, tree, check)
        elif command.name == "grep":
            lines, scan = _grep(_search(command), lines, tree, time_left, check)
            scan_index = index
        else:
            lines = _filter(command, lines, tree, check)
    suggestion = None
    if scan and scan.candidate:
        stages = [
            shlex.join([cmd.name, *(arg for opt in cmd.options for arg in opt if arg), *cmd.args])
            for cmd in commands
        ]
        stages[scan_index] = scan.candidate.render()
        suggestion = " | ".join(stages)
    return Output(lines or [], scan, suggestion)
