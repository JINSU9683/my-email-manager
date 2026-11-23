"""메인 가상 셸 결과에 보이는 원문과 조회를 근거로 등록한다."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from mailmgr.core.llm.tools import ToolCall
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.vshell import Output
from mailmgr.features.qa.ports import QaReadPort
from mailmgr.features.qa.report import SOURCE_LABELS, row_header
from mailmgr.features.qa.shell_run import (
    DATA_BANNER,
    REPEATED_ZERO_HITS,
    SH,
    TOOL_RESULT_CHARS,
    ZERO_HITS,
    ShellPage,
    ShellRunner,
    SourceBlock,
)
from mailmgr.features.qa.versions import VersionNote, file_header, register_version

MAIN_SH = replace(SH, description=SH.description + ". 보인 원문과 조회 결과에 근거 번호를 붙인다")
_LIMIT = TOOL_RESULT_CHARS - len(DATA_BANNER) - 1


@dataclass(frozen=True)
class MainShellResult:
    text: str
    evidence: tuple[int, ...]
    repeated: bool


def _details(payload: dict[str, Any]) -> str:
    lines = [payload[key][:600] for key in ("note", "error") if key in payload]
    if "searched" in payload:
        scope = json.dumps(payload["searched"], ensure_ascii=False)
        lines.append("확인 범위 " + (scope if len(scope) <= 500 else scope[:499] + "…"))
    if "suggestions" in payload:
        lines.extend(f"추천 명령 {command}" for command in payload["suggestions"] if len(command) <= 700)
    return "".join("\n" + line for line in lines)


def _version_line(entry: VersionNote) -> str:
    return f"[{entry.number}] {entry.note()}"


class MainShell:
    def __init__(
        self, read: QaReadPort, ledger: Ledger, budget: Budget, check_cancel: Callable[[], None]
    ) -> None:
        self._read, self._ledger = read, ledger
        self._shell = ShellRunner(read, budget.time_left, check_cancel, preserve_sorted_sources=True)
        self.zero_commands: set[str] = set()

    def execute(self, call: ToolCall) -> MainShellResult:
        command = call.args["command"]
        conditions = {"command": command}
        ledger = self._ledger
        numbers: list[int] = []

        def render(output: Output, room: int) -> ShellPage:
            query = output.status != 2 and not any(line.source and line.text.strip() for line in output.lines)
            heading = f"조회 조건 [{ledger.next_number}]\n" if query else ""
            pending: dict[int, tuple[SourceBlock, str]] = {}
            visible_numbers: list[int] = []
            known = {}
            for n in sorted(ledger.numbers, reverse=True):
                evidence = ledger.get(n)
                if evidence.kind == "passage":
                    key = (
                        evidence.mail_id,
                        evidence.part,
                        evidence.attachment_id,
                        evidence.blob_hash,
                        evidence.text,
                    )
                    known[key] = n

            def show(block: SourceBlock, remaining: int) -> tuple[str, str] | None:
                item = block.original
                origin = (item.row.mail_id, item.part, item.attachment_id, item.blob_hash)
                location = f" ({SOURCE_LABELS[item.part]}) {block.location}"
                next_number = ledger.next_number + len(pending)
                n = known.get((*origin, item.text))
                if n is not None and len(f"[{n}]{location}") + len(item.text) <= remaining:
                    visible_numbers.append(n)
                    return f"[{n}]{location}", item.text
                room_for_text = remaining - len(f"[{next_number}]{location}")
                visible = item.text[: max(0, room_for_text)]
                if not visible.strip():
                    return None
                n = known.get((*origin, visible), next_number)
                if n == next_number:
                    pending[n] = block, visible
                    known[(*origin, visible)] = n
                visible_numbers.append(n)
                return f"[{n}]{location}", visible

            page = self._shell.render(output.lines, max(0, room - len(heading)), show, collect_mails=True)

            def register(payload: dict[str, Any]) -> None:
                ledger.observe_mails(page.mail_ids)
                for block, visible in pending.values():
                    item = block.original
                    header = row_header(item.row)
                    if block.filename is not None:
                        header.update(file_header(block.filename, None))
                    ledger.add_visible_passage(
                        item.row.mail_id,
                        visible,
                        header=header,
                        owner_kind=item.owner_kind,
                        part=item.part,
                        attachment_id=item.attachment_id,
                        blob_hash=item.blob_hash,
                    )
                numbers.extend(visible_numbers)
                if query:
                    n = ledger.add_query(
                        SH.name,
                        conditions,
                        len(output.lines),
                        label="가상 셸 조회",
                        text=(page.text + _details(payload)).lstrip("\n"),
                    )
                    payload["query_number"] = n
                    numbers.append(n)

            return replace(page, text=heading + page.text, register=register)

        def version(digest: str, room: int) -> str | None:
            entry = register_version(
                self._read, ledger, digest, tool=SH.name, fits=lambda item: len(_version_line(item)) <= room
            )
            if entry is None:
                return None
            line = _version_line(entry)
            if len(line) > room:
                return None
            numbers.append(entry.number)
            if not entry.version.is_latest and entry.latest_first is not None:
                numbers.append(entry.latest_first)
            return line

        payload = self._shell.execute(call, render, version, limit=_LIMIT, details=_details)
        repeated = payload.get("repeated", False)
        if repeated or ("query_number" in payload and ZERO_HITS in payload.get("note", "")):
            self.zero_commands.add(command)
        if repeated:
            n = payload["query_number"]
            numbers.append(n)
            text = f"조회 조건 [{n}]\n{REPEATED_ZERO_HITS}"
        else:
            body = "\n".join(filter(None, (payload.get("output"), *payload.get("versions", ()))))
            text = (body + _details(payload)).lstrip("\n")
            if "error" not in payload:
                ledger.record_search(dict(tool=SH.name, **conditions))
        return MainShellResult(f"{DATA_BANNER}\n{text[:_LIMIT]}", tuple(dict.fromkeys(numbers)), repeated)
