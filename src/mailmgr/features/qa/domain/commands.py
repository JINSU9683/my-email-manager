"""질문 맨 앞의 슬래시 명령."""

import re
from dataclasses import dataclass

_COMMAND = re.compile(r"^/([a-z][a-z0-9_]*)(?=\s|$)")
NO_TARGET = "(대상을 지정하지 않음)"


@dataclass(frozen=True)
class Command:
    name: str
    rest: str


def parse_command(question: str) -> Command | None:
    match = _COMMAND.match(question)
    if match is None:
        return None
    return Command(match[1], question[match.end() :].strip())


def unknown_command_text(name: str) -> str:
    return f"사용할 수 없는 명령입니다: /{name}"
