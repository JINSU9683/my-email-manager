"""표준 메시지와 JSON 도구 호출 사이의 변환. 도구 실행은 호출자가 맡는다."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.name):
            raise ValueError("도구 이름 형식이 잘못되었습니다")
        if self.parameters.get("type") != "object":
            raise ValueError("도구 인자는 object JSON Schema여야 합니다")

    def native(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


class ToolsUnsupported(RuntimeError):
    """모델·연결이 표준 도구 호출을 지원하지 않는다."""


def json_instruction(tools: Sequence[ToolSpec]) -> str:
    descriptions = [dict(name=t.name, description=t.description, parameters=t.parameters) for t in tools]
    return (
        "사용할 수 있는 도구 목록:\n"
        + json.dumps(descriptions, ensure_ascii=False)
        + '\n{"tool":"이름","args":{…}} JSON 하나로만 답한다. 다른 글이나 코드 울타리는 쓰지 않는다.'
    )


def json_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """호출 이력의 ID를 이름과 연결해 비표준 연결에도 읽을 수 있게 보낸다."""
    names: dict[str, str] = {}
    result: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            for call in message.tool_calls:
                if call["id"] is not None:
                    names[call["id"]] = call["name"]
                result.append(
                    AIMessage(
                        content=json.dumps({"tool": call["name"], "args": call["args"]}, ensure_ascii=False)
                    )
                )
        elif isinstance(message, ToolMessage):
            name = message.name or names.get(message.tool_call_id, message.tool_call_id)
            result.append(HumanMessage(content=f"도구 결과({name})\n{message.text}"))
        else:
            result.append(message)
    return result


def json_system(prompt: str | None, tools: Sequence[ToolSpec]) -> list[BaseMessage]:
    return [SystemMessage(content=((prompt + "\n\n") if prompt else "") + json_instruction(tools))]


def parse_json_call(text: str) -> tuple[ToolCall, ...]:
    value = json.loads(text)
    if (
        not isinstance(value, dict)
        or set(value) != {"tool", "args"}
        or not isinstance(value["tool"], str)
        or not isinstance(value["args"], dict)
    ):
        raise ValueError("도구 호출 JSON 형식이 잘못되었습니다")
    return (ToolCall("json_" + uuid4().hex, value["tool"], value["args"]),)


def native_calls(reply: BaseMessage) -> tuple[ToolCall, ...]:
    if not isinstance(reply, AIMessage):
        return ()
    if reply.invalid_tool_calls:
        raise ValueError("도구 호출 인자 형식이 잘못되었습니다")
    return tuple(ToolCall(c["id"] or "native_" + uuid4().hex, c["name"], c["args"]) for c in reply.tool_calls)


def unsupported_error(exc: Exception) -> bool:
    """미지원 오류만 골라낸다. 서버의 오류 본문은 저장하거나 예외에 붙이지 않는다."""
    if isinstance(exc, NotImplementedError):
        return True
    response = getattr(exc, "response", None)
    code = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if code not in {400, 404, 422, 501}:
        return False
    detail = (
        str(exc) + " " + str(getattr(response, "text", "")) + " " + str(getattr(exc, "body", ""))
    ).lower()
    # Gemini 3 계열은 표준 방식의 도구 호출 이력에 thought_signature를 요구한다. 이 앱의 표준 방식은
    # 그 값을 돌려보내지 않으므로 JSON 방식으로 안내한다.
    if "thought_signature" in detail:
        return True
    return bool(
        re.search(r"\btools?\b|tool_choice|function[_ ]calling", detail)
        and re.search(r"not support|unsupported|not implemented|does not|doesn't|not available", detail)
    )
