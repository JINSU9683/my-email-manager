"""질문 문맥의 저장 원본과 모델에 보낼 사본."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage, messages_from_dict

from mailmgr.core.llm.tools import json_messages
from mailmgr.core.store import now_utc, savepoint
from mailmgr.features.qa.compact import SUMMARY_KEY, Compaction, Measurement, message_chars
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import QaReadPort
from mailmgr.features.qa.skills import SKILL_MESSAGE_KEY

REDACTED = "[제외된 메일의 내용이라 생략]"
MISSING_RESULT = "실행이 중지되어 결과 없음"
DEFAULT_FORMAT = ("", "native")
FORMAT_KEY = "_qa_format"
SKILL_KEY = "_qa_skill"
_DATE = re.compile(r"\A오늘: (\d{4}-\d{2}-\d{2})\n")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def prompt_date(message: BaseMessage) -> str | None:
    match = _DATE.match(message.text) if isinstance(message, HumanMessage) else None
    return match[1] if match else None


def _stored(message: BaseMessage) -> BaseMessage:
    if not isinstance(message.content, list):
        return message
    content: list[str | dict[Any, Any]] = []
    image_number = 0
    for block in message.content:
        if isinstance(block, dict) and block.get("type") in {"image", "image_url", "input_image"}:
            image_number += 1
            number = block.get("number", image_number)
            label = block.get("description", "이미지")
            content.append({"type": "text", "text": f"[이미지 근거 {number} · {label}]"})
        else:
            content.append(block)
    return message.model_copy(update={"content": content})


def _with_pairs(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """도구 응답은 AI 호출 바로 뒤의 도구 메시지들과 짝을 이룬다."""
    output: list[BaseMessage] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        index += 1
        output.append(message)
        if not isinstance(message, AIMessage) or not message.tool_calls:
            continue
        available = {}
        while index < len(messages) and isinstance(result := messages[index], ToolMessage):
            available[result.tool_call_id] = result
            index += 1
        for call in message.tool_calls:
            if call["id"] in available:
                output.append(available[call["id"]])
            else:
                output.append(ToolMessage(MISSING_RESULT, tool_call_id=call["id"], name=call["name"]))
    return output


def model_messages(messages: Sequence[BaseMessage], origin: tuple[str, str]) -> list[BaseMessage]:
    """공급사 값과 도구 쌍을 지금 연결에서 보낼 형식으로 준비한다."""
    output: list[BaseMessage] = []
    for message in _with_pairs(messages):
        metadata = dict(message.response_metadata)
        previous = tuple(metadata.pop(FORMAT_KEY, origin))
        metadata.pop(SKILL_KEY, None)
        metadata.pop(SUMMARY_KEY, None)
        metadata.pop(SKILL_MESSAGE_KEY, None)
        if previous != origin and isinstance(message, AIMessage):
            output.append(AIMessage(message.text, tool_calls=message.tool_calls))
        else:
            output.append(message.model_copy(update={"response_metadata": metadata}))
    if origin[1] == "json":
        expanded: list[BaseMessage] = []
        for message in output:
            # JSON 도구 이력에도 호출과 함께 쓴 자연어가 남는다.
            if (
                isinstance(message, AIMessage)
                and message.tool_calls
                and message.text
                and not message.text.lstrip().startswith(("{", "<tool_call>"))
            ):
                expanded.append(AIMessage(message.text))
            expanded.append(message)
        return json_messages(expanded)
    return output


@dataclass(frozen=True)
class Message:
    value: BaseMessage
    mail_ids: tuple[int, ...]


@dataclass
class Dialogue:
    messages: list[Message] = field(default_factory=list)
    ledger_state: dict[str, Any] = field(default_factory=dict)
    last_date: str | None = None
    start_number: int = 1
    skill_names: list[str] = field(default_factory=list)
    measurement: Measurement | None = None
    # 이 대화에서 일어난 압축 기록(평가·측정이 읽는다. 저장 대화는 qa_compaction 표에 남긴다).
    compactions: list[Compaction] = field(default_factory=list)

    def append(self, messages: Sequence[BaseMessage], mail_ids: Sequence[list[int]]) -> None:
        for message, ids in zip(messages, mail_ids, strict=True):
            self.messages.append(Message(_stored(message), tuple(ids)))
            self.last_date = prompt_date(message) or self.last_date
            if skill := message.response_metadata.get(SKILL_KEY):
                self.skill_names.append(skill[0])

    def compact(self, messages: Sequence[BaseMessage]) -> None:
        refs = sorted({mid for entry in self.messages for mid in entry.mail_ids})
        self.messages.clear()
        self.append(messages, [refs, *([] for _ in messages[1:])])

    def request(self, read: QaReadPort) -> tuple[list[BaseMessage], set[int]]:
        ledger = Ledger.load(self.ledger_state)
        refs = set(ledger.mail_ids).union(mid for entry in self.messages for mid in entry.mail_ids)
        visible = {row.mail_id for row in read.rows(sorted(refs))} if refs else set()
        output = []
        tainted = False
        for entry in self.messages:
            message = entry.value
            blocked = not visible.issuperset(entry.mail_ids)
            tainted = tainted or blocked
            if blocked or (
                tainted
                and (
                    isinstance(message, AIMessage)
                    or (isinstance(message, ToolMessage) and not entry.mail_ids)
                    or (
                        isinstance(message, HumanMessage)
                        and not message.text.startswith(("오늘: ", "새 질문: "))
                    )
                )
            ):
                if isinstance(message, AIMessage):
                    message = AIMessage(
                        REDACTED, tool_calls=[{**call, "args": {}} for call in message.tool_calls]
                    )
                else:
                    message = message.model_copy(
                        update={
                            "content": REDACTED,
                            "additional_kwargs": {},
                            "response_metadata": {},
                            **({"artifact": None} if isinstance(message, ToolMessage) else {}),
                        }
                    )
            output.append(message)
        return _with_pairs(output), visible


class EvaluationHistory(list[Turn]):
    """평가 문항 하나의 메시지와 장부를 메모리에서 이어 쓴다.

    limits를 주면 이 대화만 설정의 질문 제한 값(자동 압축·근거 방식 등)을 덮어쓴다(압축 실험).
    """

    def __init__(self, limits: Mapping[str, Any] | None = None) -> None:
        super().__init__()
        self.dialogue = Dialogue()
        self.limits = dict(limits or {})


class Transcript:
    def load(self, conn: sqlite3.Connection, conversation_id: int) -> list[BaseMessage]:
        messages = []
        for entry in self.dialogue(conn, conversation_id).messages:
            metadata = {k: v for k, v in entry.value.response_metadata.items() if k != FORMAT_KEY}
            messages.append(entry.value.model_copy(update={"response_metadata": metadata}))
        return _with_pairs(messages)

    def dialogue(self, conn: sqlite3.Connection, conversation_id: int) -> Dialogue:
        messages = []
        for row in conn.execute(
            "SELECT * FROM qa_message WHERE conversation_id=? ORDER BY seq", (conversation_id,)
        ):
            [message] = messages_from_dict([json.loads(row["content"])])
            message.response_metadata[FORMAT_KEY] = (row["endpoint_kind"], row["tool_mode"])
            messages.append(Message(message, tuple(json.loads(row["mail_ids"]))))
        ledger: dict[str, Any] = {"evidence": [], "images": []}
        for row in conn.execute(
            "SELECT kind,entry FROM qa_ledger WHERE conversation_id=? ORDER BY number", (conversation_id,)
        ):
            ledger[row["kind"]].append(json.loads(row["entry"]))
        observed = conn.execute(
            "SELECT o.mail_ids FROM qa_observed_mail o JOIN qa_turn t ON t.id=o.turn_id"
            " WHERE t.conversation_id=? ORDER BY t.seq DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        ledger["observed"] = json.loads(observed["mail_ids"]) if observed else []
        last_date = conn.execute(
            "SELECT last_prompt_date FROM qa_conversation WHERE id=?", (conversation_id,)
        )
        highest = conn.execute(
            "SELECT COALESCE(MAX(c.number),0) FROM qa_citation c JOIN qa_turn t ON t.id=c.turn_id"
            " WHERE t.conversation_id=?",
            (conversation_id,),
        )
        names = conn.execute(
            "SELECT name FROM qa_skill_read WHERE conversation_id=? ORDER BY id", (conversation_id,)
        )
        return Dialogue(
            messages, ledger, last_date.fetchone()[0], highest.fetchone()[0] + 1, [row[0] for row in names]
        )

    def append(
        self,
        conn: sqlite3.Connection,
        conversation_id: int,
        turn_id: int,
        messages: Sequence[BaseMessage],
        mail_ids: Sequence[list[int]],
        *,
        ledger_state: Mapping[str, Any] | None = None,
    ) -> None:
        with savepoint(conn, "qa_append"):
            last = conn.execute(
                "SELECT COALESCE(MAX(seq),0) FROM qa_message WHERE conversation_id=?", (conversation_id,)
            ).fetchone()[0]
            for seq, (message, ids) in enumerate(zip(messages, mail_ids, strict=True), last + 1):
                self._write(conn, conversation_id, turn_id, seq, message, ids)
            seen = {mid for ids in mail_ids for mid in ids}
            state = ledger_state or {}
            if "observed" in state:
                observed = state["observed"]
                conn.execute(
                    "INSERT INTO qa_observed_mail VALUES (?,?)"
                    " ON CONFLICT(turn_id) DO UPDATE SET mail_ids=excluded.mail_ids",
                    (turn_id, _json(observed)),
                )
                seen.update(observed)
            for kind in ("evidence", "images"):
                entries = state.get(kind, ())
                current = [entry for entry in entries if entry.get("turn_id") == turn_id]
                for entry in current:
                    seen.update(entry.get("mail_ids", ()))
                    if (mid := entry.get("mail_id")) is not None:
                        seen.add(mid)
                conn.executemany(
                    "INSERT OR IGNORE INTO qa_ledger VALUES (?,?,?,?,?)",
                    [(conversation_id, turn_id, kind, entry["number"], _json(entry)) for entry in current],
                )
            conn.executemany(
                "INSERT OR IGNORE INTO qa_turn_mail VALUES (?,?)", [(turn_id, mid) for mid in seen]
            )

    def _write(
        self,
        conn: sqlite3.Connection,
        conversation_id: int,
        turn_id: int | None,
        seq: int,
        message: BaseMessage,
        mail_ids: Iterable[int],
    ) -> None:
        metadata = dict(message.response_metadata)
        endpoint, mode = metadata.pop(FORMAT_KEY, DEFAULT_FORMAT)
        skill = metadata.pop(SKILL_KEY, None)
        message = _stored(message).model_copy(update={"response_metadata": metadata})
        data = {"type": message.type, "data": message.model_dump(mode="json")}
        date = prompt_date(message)
        conn.execute(
            "INSERT INTO qa_message VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                conversation_id,
                turn_id,
                seq,
                message.type,
                _json(data),
                _json(sorted(set(mail_ids))),
                message_chars(message),
                now_utc(),
                endpoint,
                mode,
                date,
            ),
        )
        if date:
            conn.execute("UPDATE qa_conversation SET last_prompt_date=? WHERE id=?", (date, conversation_id))
        if skill and turn_id is not None:
            conn.execute(
                "INSERT INTO qa_skill_read(conversation_id,turn_id,name,digest) VALUES (?,?,?,?)",
                (conversation_id, turn_id, *skill),
            )

    def drop_turn(self, conn: sqlite3.Connection, turn_id: int) -> None:
        with savepoint(conn, "qa_drop_turn"):
            conn.execute("DELETE FROM qa_message WHERE turn_id=?", (turn_id,))
            conn.execute("DELETE FROM qa_ledger WHERE turn_id=?", (turn_id,))
            conn.execute("DELETE FROM qa_observed_mail WHERE turn_id=?", (turn_id,))
            conn.execute("DELETE FROM qa_skill_read WHERE turn_id=?", (turn_id,))
            conn.execute(
                "UPDATE qa_conversation SET last_prompt_date=(SELECT prompt_date FROM qa_message m"
                " WHERE m.conversation_id=qa_conversation.id AND prompt_date IS NOT NULL"
                " ORDER BY seq DESC LIMIT 1)"
                " WHERE id=(SELECT conversation_id FROM qa_turn WHERE id=?)",
                (turn_id,),
            )

    def replace_with_summary(
        self,
        conn: sqlite3.Connection,
        conversation_id: int,
        summary_message: BaseMessage,
        keep_from_turn: int | None,
        *,
        following: Sequence[BaseMessage] = (),
        turn_id: int | None = None,
        visible_mails: set[int] | None = None,
    ) -> None:
        with savepoint(conn, "qa_replace_summary"):
            rows = conn.execute(
                "DELETE FROM qa_message WHERE conversation_id=?"
                " AND (? IS NULL OR turn_id IS NULL OR turn_id<?)"
                " RETURNING mail_ids",
                (conversation_id, keep_from_turn, keep_from_turn),
            ).fetchall()
            mails = {mid for row in rows for mid in json.loads(row["mail_ids"])}
            if visible_mails is not None:
                mails.intersection_update(visible_mails)
            seq = conn.execute(
                "SELECT COALESCE(MIN(seq)-?,1) FROM qa_message WHERE conversation_id=?",
                (1 + len(following), conversation_id),
            ).fetchone()[0]
            for offset, message in enumerate((summary_message, *following)):
                self._write(
                    conn, conversation_id, turn_id, seq + offset, message, mails if not offset else ()
                )

    def replace_mail(self, conn: sqlite3.Connection, old: int, new: int) -> None:
        """대화에서 읽기 경계를 확인할 메일 번호를 다시 잇는다."""
        conn.execute(
            "UPDATE qa_message SET mail_ids=(SELECT json_group_array(DISTINCT"
            " CASE WHEN value=? THEN ? ELSE value END)"
            " FROM json_each(mail_ids)) WHERE EXISTS(SELECT 1 FROM json_each(mail_ids) WHERE value=?)",
            (old, new, old),
        )
        rows = conn.execute(
            "SELECT conversation_id,kind,number,entry FROM qa_ledger"
            " WHERE json_extract(entry,'$.mail_id')=?"
            " OR EXISTS(SELECT 1 FROM json_each(entry,'$.mail_ids') WHERE value=?)",
            (old, old),
        ).fetchall()
        for conversation_id, kind, number, data in rows:
            entry = json.loads(data)
            if entry.get("mail_id") == old:
                entry["mail_id"] = new
            if "mail_ids" in entry:
                entry["mail_ids"] = list(
                    dict.fromkeys(new if mid == old else mid for mid in entry["mail_ids"])
                )
            header = entry.get("header") or {}
            if header.get("mail_id") == old:
                header["mail_id"] = new
            conn.execute(
                "UPDATE qa_ledger SET entry=? WHERE conversation_id=? AND kind=? AND number=?",
                (_json(entry), conversation_id, kind, number),
            )
        observed = conn.execute(
            "SELECT turn_id,mail_ids FROM qa_observed_mail"
            " WHERE EXISTS(SELECT 1 FROM json_each(mail_ids) WHERE value=?)",
            (old,),
        ).fetchall()
        for turn_id, mail_ids in observed:
            newest_first = dict.fromkeys(new if mid == old else mid for mid in reversed(json.loads(mail_ids)))
            conn.execute(
                "UPDATE qa_observed_mail SET mail_ids=? WHERE turn_id=?",
                (_json(list(reversed(newest_first))), turn_id),
            )
