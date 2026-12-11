"""표준 메시지와 JSON 도구 호출 사이의 변환. 도구 실행은 호출자가 맡는다."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.tool import ToolCall as ToolCallDict

from mailmgr.core.llm.rate_limit import http_status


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


def json_instruction(tools: Sequence[ToolSpec], *, cli: bool = False) -> str:
    descriptions = [dict(name=t.name, description=t.description, parameters=t.parameters) for t in tools]
    shape = (
        '형식은 {"calls":[{"tool":"이름","args":"{…}"}]}이다. '
        "호출은 한 번에 1~3개, args는 JSON 객체를 글로 인코딩한 값이다."
        if cli
        else '{"tool":"이름","args":{…}} JSON 하나로만 답한다.'
    )
    return (
        "사용할 수 있는 도구 목록:\n"
        + json.dumps(descriptions, ensure_ascii=False)
        + "\n"
        + shape
        + " 다른 글이나 코드 울타리는 쓰지 않는다."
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


def json_system(prompt: str | None, tools: Sequence[ToolSpec], *, cli: bool = False) -> list[BaseMessage]:
    return [SystemMessage(content=((prompt + "\n\n") if prompt else "") + json_instruction(tools, cli=cli))]


def cli_tool_schema(tools: Sequence[ToolSpec]) -> dict[str, Any]:
    # 다양한 선택 인자·기본값을 CLI 구조화 스키마에서 공통으로 표현할 수 있도록
    # 문자열로 전달한다. 구체적인 인자는 프롬프트로 안내하고 실행 시 검증한다.
    call = dict(
        type="object",
        additionalProperties=False,
        required=["tool", "args"],
        properties={"tool": {"type": "string", "enum": [t.name for t in tools]}, "args": {"type": "string"}},
    )
    return dict(
        type="object",
        additionalProperties=False,
        required=["calls"],
        properties={"calls": {"type": "array", "minItems": 1, "maxItems": 3, "items": call}},
    )


def parse_cli_calls(text: str) -> tuple[ToolCall, ...]:
    value = json.loads(text)
    calls = value.get("calls") if isinstance(value, dict) and set(value) == {"calls"} else None
    if not isinstance(calls, list) or not 1 <= len(calls) <= 3:
        raise ValueError("도구 호출 목록 형식 오류")
    result = []
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"tool", "args"} or not isinstance(call["tool"], str):
            raise ValueError("도구 호출 형식 오류")
        args = call["args"]
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict):
            raise ValueError("도구 인자 형식 오류")
        result.append(ToolCall("json_" + uuid4().hex, call["tool"], args))
    return tuple(result)


def parse_json_call(text: str) -> tuple[ToolCall, ...]:
    """JSON 방식 응답을 도구 호출 하나로 읽는다.

    너그럽게 읽는 것은 둘뿐이다: `args` 감싸기가 없으면 `tool`을 뺀 나머지 키를 인자로 보고,
    첫 `{` 앞과 마지막 `}` 뒤의 글자는 버린다. 인자 이름은 도구 실행 쪽에서 검사한다.
    """
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start:
            raise ValueError("도구 호출 JSON 형식이 잘못되었습니다") from None
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict) or not isinstance(value.get("tool"), str):
        raise ValueError("도구 호출 JSON 형식이 잘못되었습니다")
    if "args" in value:
        if set(value) != {"tool", "args"} or not isinstance(value["args"], dict):
            raise ValueError("도구 호출 JSON 형식이 잘못되었습니다")
        args = value["args"]
    else:
        args = {k: v for k, v in value.items() if k != "tool"}
    return (ToolCall("json_" + uuid4().hex, value["tool"], args),)


# 응답 내용 안에서 도구 호출 하나를 나타내는 블록 종류(Claude `tool_use`, LangChain 표준 `tool_call`).
_CALL_BLOCKS = frozenset({"tool_use", "tool_call", "function_call"})


def history_message(original: BaseMessage | None, calls: Sequence[ToolCall]) -> AIMessage:
    """이력에 넣을 도구 호출 메시지. 원본 응답이 있으면 복사해 공급사 값(생각 서명 등)을 지킨다.

    `calls`는 원본 도구 호출의 앞부분을 같은 순서로 담고 ID만 바뀔 수 있다. 원본이 없거나 맞지 않으면
    (JSON 방식, 글로 쓴 호출) 새로 만든다.
    """
    rebuilt = [ToolCallDict(name=c.name, args=c.args, id=c.id, type="tool_call") for c in calls]
    if (
        not isinstance(original, AIMessage)
        or len(original.tool_calls) < len(calls)
        or any(o["name"] != c.name for o, c in zip(original.tool_calls, calls, strict=False))
    ):
        return AIMessage(content="", tool_calls=rebuilt)
    ids = {o["id"]: c.id for o, c in zip(original.tool_calls, calls, strict=False) if o["id"]}
    old = ids.keys() | {o["id"] for o in original.tool_calls[len(calls) :] if o["id"]}

    def rekey(value: Any) -> Any:
        # 도구 호출 ID를 키로 쓰는 공급사 값(Gemini 서명 표)은 새 ID로 옮기고 잘린 호출은 뺀다.
        if isinstance(value, dict) and value and set(value) <= old:
            return {ids[k]: v for k, v in value.items() if k in ids}
        return value

    def block(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        if item.get("type") in _CALL_BLOCKS and item.get("id") in old:
            return {**item, "id": ids[item["id"]]} if item["id"] in ids else None
        index = item.get("index")
        if item.get("type") == "function_call_signature" and isinstance(index, int) and index >= len(calls):
            return None
        return item

    content: str | list[str | dict[Any, Any]] = original.content
    if isinstance(content, list):
        content = [b for b in (block(item) for item in content) if b is not None]
    return original.model_copy(
        update={
            "content": content,
            "additional_kwargs": {k: rekey(v) for k, v in original.additional_kwargs.items()},
            "tool_calls": rebuilt,
            "invalid_tool_calls": [],
        }
    )


def without_args(message: AIMessage, *, drop_text: bool = False) -> AIMessage:
    """문맥을 줄이려고 도구 호출 인자(와 글 블록)를 비운 복사본.

    `additional_kwargs`와 글이 아닌 내용 블록(생각 서명·생각·도구 호출 블록)은 남긴다.
    """
    update: dict[str, Any] = {"tool_calls": [{**c, "args": {}} for c in message.tool_calls]}
    if drop_text:
        content = message.content
        update["content"] = (
            ""
            if isinstance(content, str)
            else [b for b in content if isinstance(b, dict) and b.get("type") != "text"]
        )
    return message.model_copy(update=update)


def _call_name(name: object) -> str:
    text = " ".join(str(name or "").split())[:64]
    return text or "(이름 없음)"


def call_problems(
    reply: BaseMessage, text: str, tools: Sequence[ToolSpec], *, cli: bool, json_mode: bool
) -> tuple[str, ...]:
    """받지 못한 도구 호출의 이유(모델에 돌려줄 문구). 인자 값은 담지 않는다. 문제가 없으면 빈 튜플."""
    names = [t.name for t in tools]
    try:
        if cli:
            calls = parse_cli_calls(text)
        elif json_mode:
            calls = parse_json_call(text)
        else:
            calls = native_calls(reply)
    except ValueError:
        if not cli and not json_mode and isinstance(reply, AIMessage) and reply.invalid_tool_calls:
            return tuple(
                f"{_call_name(c.get('name'))}: 인자가 JSON 객체 형식이 아닙니다"
                for c in reply.invalid_tool_calls
            )
        shape = '{"calls":[{"tool":"이름","args":"{…}"}]}' if cli else '{"tool":"이름","args":{…}}'
        return (f"도구 호출 형식이 잘못되었습니다. 형식: {shape}",)
    allowed = ", ".join(names)
    return tuple(
        f"{_call_name(c.name)}: 없는 도구입니다. 쓸 수 있는 도구: {allowed}"
        for c in calls
        if c.name not in names
    )


def native_calls(reply: BaseMessage) -> tuple[ToolCall, ...]:
    if not isinstance(reply, AIMessage):
        return ()
    if reply.invalid_tool_calls:
        raise ValueError("도구 호출 인자 형식이 잘못되었습니다")
    return tuple(ToolCall(c["id"] or "native_" + uuid4().hex, c["name"], c["args"]) for c in reply.tool_calls)


def unsupported_error(exc: Exception) -> bool:
    """미지원 오류만 골라낸다. 서버의 오류 본문은 저장하거나 예외에 붙이지 않는다.

    생각 서명 누락 같은 이력 형식 오류는 미지원이 아니다. 연결 계층이 응답 원본을 보존해야 하는 문제다.
    """
    if isinstance(exc, NotImplementedError):
        return True
    response = getattr(exc, "response", None)
    code = http_status(exc) or getattr(response, "status_code", None)
    if code not in {400, 404, 422, 501}:
        return False
    detail = (
        str(exc) + " " + str(getattr(response, "text", "")) + " " + str(getattr(exc, "body", ""))
    ).lower()
    return bool(
        re.search(r"\btools?\b|tool_choice|function[_ ]calling", detail)
        and re.search(r"not support|unsupported|not implemented|does not|doesn't|not available", detail)
    )
