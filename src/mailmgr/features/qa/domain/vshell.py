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
    basic_grep_pattern,
    grep_text,
)

SUPPORTED = "ls·find·grep·egrep·cat·head·tail·sed -n·wc·sort·uniq·echo·true·false와 |·;·&&·||"
COMMAND_CHARS = 10_000
_REGEX_SYNTAX = re.compile(
    r"\\(?:[pPN]\{[^}]*\}|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|\w)"
    r"|\[(?:\\.|[^\]\\])*\]|\{\d+(?:,\d*)?\}|\(\?[aiLmsuxfwV01-]+[:)]"
)
_WORD = re.compile(r"[^\W_]+(?:[-_][^\W_]+)*")
_EXPANSION = re.compile(r"\$[({a-zA-Z0-9_?!#@*$-]")
_SED = re.compile(r"([1-9][0-9]{0,8})(?:,([1-9][0-9]{0,8}))?p")
_STDERR = re.compile(r"2(?:>[ \t]*/dev/null|>&[ \t]*1)(?=$|[\t ;&|<>])")
_GREP = {"grep", "egrep"}


class ShellError(ValueError):
    """모델에게 표시할 가상 셸 오류."""


@dataclass(frozen=True)
class Entry:
    path: str
    title: str = ""
    directory: bool = False
    mail_id: int | None = None
    target: str | None = None
    summary: str = ""


@dataclass(frozen=True)
class Line:
    text: str
    path: str = ""
    number: int = 0
    source: str | None = None
    numbered: bool = False
    mail_id: int | None = None
    derived_mails: tuple[int, ...] = ()
    summary: str = ""


def source_mails(lines: Iterable[Line]) -> tuple[int, ...]:
    return tuple(
        dict.fromkeys(mid for line in lines for mid in (line.mail_id, *line.derived_mails) if mid is not None)
    )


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
    error: str | None = None

    def values(self, flag: str) -> tuple[str, ...]:
        return tuple(value for key, value in self.options if key == flag)

    def has(self, flag: str) -> bool:
        return any(key == flag for key, _ in self.options)


@dataclass(frozen=True)
class Pipeline:
    connector: str
    commands: tuple[Command, ...]
    words: tuple[tuple[str, ...], ...]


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
        flags = "".join(flag for flag in "rinlcowFEPv" if flag in self.flags)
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
        if not word or word == text:
            return None
        return replace(self, patterns=(word,), flags=(self.flags - {"E", "P"}) | {"F"})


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
    status: int
    errors: tuple[str, ...]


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


def _segments(text: str) -> list[tuple[tuple[str, ...], str]]:
    result = []
    fragments: list[str] = []
    quote = ""
    word = False
    start = index = 0

    def words(end: int) -> tuple[str, ...]:
        return tuple(shlex.split(" ".join([*fragments, text[start:end]])))

    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            index += 2
            word = True
            continue
        if char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote = char
        elif quote != "'" and (char == "\x60" or _EXPANSION.match(text, index)):
            raise ShellError("명령 치환과 환경 변수는 쓸 수 없습니다")
        elif not quote:
            if char == "2" and not word and (redirect := _STDERR.match(text, index)):
                fragments.append(text[start:index])
                start = index = redirect.end()
                continue
            pair = text[index : index + 2]
            if pair in {"&&", "||"} or char in "|;":
                operator = pair if pair in {"&&", "||"} else char
                part = words(index)
                if not part:
                    raise ShellError("연산자 앞에 명령이 필요합니다")
                result.append((part, operator))
                fragments.clear()
                start = index = index + len(operator)
                word = False
                continue
            if char in "&<>()":
                raise ShellError("허용된 연결과 오류 출력 리다이렉션만 쓸 수 있습니다")
        word = bool(quote) or not char.isspace()
        index += 1
    last = words(len(text))
    if last:
        return [*result, (last, "")]
    if result and result[-1][1] == ";":
        return result
    raise ShellError("명령이 필요합니다")


def _command(words: tuple[str, ...]) -> Command:
    name, *args = words
    if name in {"find", "echo", "true", "false"}:
        return Command(name, (), tuple(args))
    simple = {
        "ls": "la",  # -a는 받되 무시한다(숨김 파일 없음, 2026-11-29 사용자 결정)
        "cat": "",
        "head": "n:",
        "tail": "n:",
        "sed": "n",
        "wc": "l",
        "sort": "",
        "uniq": "c",
    }
    if name not in simple and name not in _GREP:
        return Command(name, (), (), "지원하지 않는 명령입니다")
    grep = name in _GREP
    try:
        opts, values = getopt.gnu_getopt(
            args, "rRinlcowFEPvm:A:B:C:e:" if grep else simple[name], ["include="] if grep else []
        )
    except getopt.GetoptError:
        return Command(name, (), (), f"{name}의 옵션을 확인하세요")
    if name == "ls":
        opts = [(flag, value) for flag, value in opts if flag != "-a"]
    return Command(name, tuple(opts), tuple(values))


def parse(text: object) -> tuple[Pipeline, ...]:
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
    pipelines = []
    stages: list[tuple[str, ...]] = []
    connector = ";"
    for words, following in segments:
        stages.append(words)
        if following != "|":
            pipelines.append(Pipeline(connector, tuple(map(_command, stages)), tuple(stages)))
            stages.clear()
            connector = following
    return tuple(pipelines)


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
    if command.name == "egrep":
        flags.add("E")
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
        elif flag in "rRinlcowFEPv":
            flags.add(flag.lower() if flag == "R" else flag)
    if len(flags & {"F", "E", "P"}) > 1:
        raise ShellError("grep은 -F·-E·-P 중 하나만 받습니다")
    return Search(
        patterns,
        paths,
        frozenset(flags),
        command.values("--include"),
        before,
        after,
        maximum,
    )


type ProgramKey = tuple[tuple[str, tuple[Command | Search, ...]], ...]


def signature(program: tuple[Pipeline, ...]) -> ProgramKey | None:
    result = []
    for pipeline in program:
        stages: list[Command | Search] = []
        for index, command in enumerate(pipeline.commands):
            if command.error:
                return None
            if command.name not in _GREP:
                stages.append(command)
                continue
            try:
                search = _search(command)
            except ShellError:
                return None
            if index == 0 and search.paths == (".",):
                search = replace(search, paths=())
            stages.append(replace(search, flags=search.flags - {"r"}))
        result.append((pipeline.connector, tuple(stages)))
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


def _find_expression(args: tuple[str, ...]) -> tuple[tuple[str, ...], Callable[[Entry], bool]]:
    roots = args[:1] if args and not args[0].startswith("-") and args[0] not in {"!", "(", ")"} else ()
    tokens = args[len(roots) :]
    if not tokens:
        return roots, lambda _: True

    aliases = {"-or": "-o", "-not": "!"}
    precedence = {"(": 0, "-o": 1, "-a": 2, "!": 3}
    operators: list[str] = []
    expression: list[str | Callable[[Entry], bool]] = []
    expect_operand = True
    index = 0

    def binary(operator: str) -> None:
        while operators and precedence[operators[-1]] >= precedence[operator]:
            expression.append(operators.pop())
        operators.append(operator)

    while index < len(tokens):
        part = aliases.get(tokens[index], tokens[index])
        index += 1
        if part in {"-a", "-o", ")"}:
            if expect_operand:
                raise ShellError("find 연산자에 조건이 필요합니다")
            if part == ")":
                while operators and operators[-1] != "(":
                    expression.append(operators.pop())
                if not operators:
                    raise ShellError("find 괄호가 맞지 않습니다")
                operators.pop()
            else:
                binary(part)
                expect_operand = True
            continue
        if not expect_operand:
            binary("-a")
        if part in {"!", "("}:
            operators.append(part)
            expect_operand = True
            continue
        if part not in {"-name", "-iname", "-path", "-type"} or index == len(tokens):
            raise ShellError("find는 -name·-iname·-path·-type 조건과 -a·-o·!·괄호를 받습니다")
        value = tokens[index]
        index += 1
        if part == "-type" and value not in {"f", "d"}:
            raise ShellError("find의 -type은 f 또는 d여야 합니다")
        expression.append(_name_filter(part, value))
        expect_operand = False
    if expect_operand or "(" in operators:
        raise ShellError("find 조건 또는 괄호가 닫히지 않았습니다")
    expression.extend(reversed(operators))

    def accepts(entry: Entry) -> bool:
        stack: list[bool] = []
        for part in expression:
            if callable(part):
                stack.append(part(entry))
            elif part == "!":
                stack[-1] = not stack[-1]
            else:
                right = stack.pop()
                left = stack.pop()
                stack.append(left and right if part == "-a" else left or right)
        return stack[0]

    return roots, accepts


def _listing_text(entry: Entry, *, with_title: bool) -> str:
    path = entry.path + "/" if entry.directory and entry.path != "." else entry.path
    title = "  " + " ".join(entry.title.split())[:300] if entry.title and with_title else ""
    return path + title


def _entry_summary(entry: Entry) -> str:
    return " ".join(entry.summary.split())


def _listing(command: Command, tree: Tree, check: Callable[[], None]) -> list[Line]:
    find = command.name == "find"
    detailed = find or command.has("-l")
    paths, accepts = _find_expression(command.args) if find else (command.args, lambda _: True)
    roots = tuple(map(virtual_path, paths)) or (".",)
    entries = tree.entries(roots, recursive=find, check=check)
    result = []
    for entry in entries:
        if accepts(entry):
            related = (entry.mail_id,) if entry.mail_id is not None else ()
            result.append(
                Line(
                    _listing_text(entry, with_title=detailed),
                    derived_mails=related,
                    summary=_entry_summary(entry) if detailed else "",
                )
            )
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
    command: Command,
    lines: Sequence[Line] | None,
    tree: Tree,
    check: Callable[[], None],
    preserve_sorted_sources: bool,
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
        return [Line(size_text, derived_mails=source_mails(lines))]
    if name == "sort":
        ordered = sorted(lines, key=lambda line: line.text)
        return [
            line
            if preserve_sorted_sources and line.source
            else Line(line.text, derived_mails=source_mails((line,)), summary=line.summary)
            for line in ordered
        ]
    result: list[Line] = []
    group: list[Line] = []

    def unique() -> Line:
        first = group[0]
        if command.has("-c"):
            return Line(f"{len(group)} {first.text}", derived_mails=source_mails(group))
        return first

    for line in lines:
        check()
        if group and group[0].text != line.text:
            result.append(unique())
            group.clear()
        group.append(line)
    if group:
        result.append(unique())
    return result


def _grep_result(
    lines: Sequence[Line],
    search: Search,
    options: GrepOptions,
    timeout: float,
    label: str,
    *,
    entry: Entry | None = None,
) -> tuple[list[Line], int]:
    if search.maximum == 0 or not lines:
        return [], 0
    text = "\n".join(line.text for line in lines)
    options = replace(options, max_count=search.maximum if search.maximum is not None else len(lines))
    result = grep_text(text + "\n", options, timeout=timeout, clamp_output=False)
    hits = min(result.total, search.maximum) if search.maximum is not None else result.total
    if "l" in search.flags:
        if not hits:
            return [], 0
        if entry is not None:
            return [
                Line(
                    _listing_text(entry, with_title=True),
                    derived_mails=source_mails(lines),
                    summary=_entry_summary(entry),
                )
            ], hits
        return [Line(label or "(표준 입력)", derived_mails=source_mails(lines))], hits
    if "c" in search.flags:
        return [Line(f"{label}: {hits}" if label else str(hits), derived_mails=source_mails(lines))], hits
    if "o" in search.flags:
        out = []
        for number, value in result.only:
            line = lines[number - 1]
            prefix = f"{line.path}:{line.number}: " if "n" in search.flags and line.path else ""
            out.append(Line(prefix + value, derived_mails=source_mails((line,))))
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
    fixed = "F" in flags
    patterns = search.patterns if flags & {"F", "E", "P"} else tuple(map(basic_grep_pattern, search.patterns))
    pattern = patterns[0]
    if len(patterns) > 1:
        alternatives = [re.escape(value) if fixed else value for value in patterns]
        pattern = "(?|" + "|".join(f"(?:{value})" for value in alternatives) + ")"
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
                result, count = _grep_result(doc, search, options, remaining(), entry.path, entry=entry)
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


def _run_pipeline(
    pipeline: Pipeline,
    tree: Tree,
    time_left: Callable[[], float],
    check: Callable[[], None],
    preserve_sorted_sources: bool,
) -> Output:
    lines: Sequence[Line] | None = None
    scan = None
    scan_index = 0
    status = 0
    errors = []
    for index, command in enumerate(pipeline.commands):
        check()
        name = command.name
        status = 0
        try:
            if command.error:
                raise ShellError(command.error)
            if name in {"ls", "find"}:
                lines = _listing(command, tree, check)
            elif name in _GREP:
                lines, scan = _grep(_search(command), lines, tree, time_left, check)
                scan_index = index
                status = 0 if scan.hits else 1
            elif name == "echo":
                lines = [Line(" ".join(command.args))]
            elif name in {"true", "false"}:
                lines = []
                status = int(name == "false")
            else:
                lines = _filter(command, lines, tree, check, preserve_sorted_sources)
        except (ShellError, GrepError) as exc:
            lines = []
            status = 2
            errors.append(str(exc))
    suggestion = None
    if scan and scan.candidate:
        stages = [shlex.join(words) for words in pipeline.words]
        stages[scan_index] = scan.candidate.render()
        suggestion = " | ".join(stages)
    return Output(lines or [], scan, suggestion, status, tuple(errors))


def run(
    program: tuple[Pipeline, ...],
    tree: Tree,
    time_left: Callable[[], float],
    check: Callable[[], None],
    *,
    preserve_sorted_sources: bool = False,
) -> Output:
    if len(program) == 1:
        return _run_pipeline(program[0], tree, time_left, check, preserve_sorted_sources)
    lines: list[Line] = []
    errors: list[str] = []
    scans: list[tuple[int, Scan, str | None]] = []
    status = 0
    for index, pipeline in enumerate(program):
        if (pipeline.connector == "&&" and status) or (pipeline.connector == "||" and not status):
            continue
        output = _run_pipeline(pipeline, tree, time_left, check, preserve_sorted_sources)
        lines.extend(output.lines)
        errors.extend(output.errors)
        status = output.status
        if output.scan is not None:
            scans.append((index, output.scan, output.suggestion))
    if not scans:
        return Output(lines, None, None, status, tuple(errors))
    index, scan, suggestion = next((item for item in scans if item[1].partial), scans[-1])
    scan = replace(scan, hits=sum(item.hits for _, item, _ in scans))
    if suggestion and (scan.partial or not scan.hits):
        parts = [" | ".join(shlex.join(words) for words in pipeline.words) for pipeline in program]
        parts[index] = suggestion
        suggestion = parts[0] + "".join(
            f" {pipeline.connector} {part}" for pipeline, part in zip(program[1:], parts[1:], strict=True)
        )
    return Output(lines, scan, suggestion, status, tuple(errors))
