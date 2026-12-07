"""비신뢰 모델 응답 검증과 요약 규칙."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from mailmgr.core.markdown.text import plain_text

QUOTED_IMAGE_RELATION = "인용 부분에 다시 실린 이미지"
MAIL_SUMMARY_MAX_CHARS = 150  # 프롬프트 목표는 100자 이내, 검증·저장 상한은 150자(2026-12-07)
REPLY_BODY_CHARS = 1500
MAIL_BODY_CHARS = 6000  # 메일 해석에 넣는 본문 최대 글자 수
MIN_BODY_CHARS = 300  # 문맥이 아주 짧아도 본문 앞부분은 넣는다
MIN_REPLY_BODY_CHARS = 200  # 남은 예산이 이보다 작으면 회신 대상 본문은 비운다

_REFUSAL = re.compile(r"이미지가?\s*(없|보이지|제공되지)|볼 수 없|cannot see|no image|unable to view", re.I)


class VisionRefused(ValueError):
    """비전 모델이 이미지를 읽기를 거부했다."""


@dataclass(frozen=True)
class VisionReading:
    text_md: str
    description: str
    status: str = "done"


def squash_repeats(text: str) -> str:
    out: list[str] = []
    run = 0
    for line in text.splitlines():
        run = run + 1 if out and line == out[-1] else 1
        if run <= 2:
            out.append(line)
    return "\n".join(out)


def parse_vision_reply(reply: str) -> VisionReading:
    text = reply.strip()
    if _REFUSAL.search(text[:200]) and len(text) < 400:
        raise VisionRefused("비전 거부")
    match = re.search(r"(?:^|\n)\s*\**\s*설명\s*\**\s*[:：]\s*\**\s*(.*)$", text, re.S)
    if match is None or not match.group(1).strip():
        raise ValueError("설명: 형식이 없다")
    body = squash_repeats(text[: match.start()].strip())
    if body in {"없음", "(없음)", "-", "글자 없음"}:
        body = ""
    return VisionReading(body, " ".join(match.group(1).split()))


def clip_words(text: str, limit: int) -> str:
    """limit 이하면 그대로 두고, 넘으면 limit-1자 안의 마지막 단어 경계에서 잘라 …를 붙인다."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    prefix = text[: limit - 1]
    boundary = re.search(r"\s+\S*$", prefix)
    if boundary and boundary.start() > 0:
        prefix = prefix[: boundary.start()]
    return prefix.rstrip() + "…"


@dataclass(frozen=True)
class ReplyContext:
    source: str  # "parent" | "quote"
    mail_id: int | None
    sender: str | None
    body: str
    attachments: tuple[str, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sender": self.sender,
            "body": self.body,
            "attachments": list(self.attachments),
        }


def summary_rule(body: str, state: str, has_reply: bool = False) -> tuple[str, str]:
    """서명이 제거된 본문으로 방법과 규칙 요약을 정한다. llm의 요약은 모델이 만든다."""
    body = plain_text(body)
    if state == "record_only":
        return "record_only", clip_words(body, 100)
    if has_reply:
        return "llm", ""
    if len(body) <= 100:
        return "body", body
    return "llm", ""


@dataclass(frozen=True)
class MailReading:
    summary: str
    relations: dict[str, str]


def parse_mail_reply(reply: str, ids: set[str]) -> MailReading:
    """JSON 하나, 150자 한도, 누락·중복·모르는 관계 ID를 검증한다."""
    text = reply.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
        raise ValueError("summary 문자열이 없다")
    summary = data["summary"].strip()
    if not summary or len(summary) > MAIL_SUMMARY_MAX_CHARS:
        raise ValueError(f"요약은 1~{MAIL_SUMMARY_MAX_CHARS}자여야 한다")
    relations = data.get("relations")
    if not isinstance(relations, list):
        raise ValueError("relations 배열이 없다")
    result: dict[str, str] = {}
    for item in relations:
        if not isinstance(item, dict):
            raise ValueError("관계 객체가 아니다")
        key, relation = item.get("id"), item.get("relation")
        if not isinstance(key, str) or key not in ids or key in result:
            raise ValueError("관계 ID가 잘못됐다")
        if not isinstance(relation, str) or not relation.strip():
            raise ValueError("빈 관계")
        result[key] = relation.strip()
    if set(result) != ids:
        raise ValueError("관계가 누락됐다")
    return MailReading(summary, result)


DESCRIPTION_CHARS = 12000


def description_prompt(text: str, limit: int = DESCRIPTION_CHARS) -> str:
    """첨부 설명 입력. limit은 모델 문맥 길이에 맞춘 글자 수(게이트웨이가 정한다)."""
    return f"<문서>\n{text[: min(DESCRIPTION_CHARS, limit)]}\n</문서>"


def fit_mail_message(
    data: dict[str, Any],
    body: str,
    reply: dict[str, Any] | None,
    limit: int,
) -> dict[str, Any]:
    """제목·첨부 설명·이 메일 본문을 먼저 넣고, 남는 예산에 회신 대상 본문을 맞춘다."""
    base = {**data, "body": ""}
    if reply is None:
        room = max(MIN_BODY_CHARS, limit - len(json.dumps(base, ensure_ascii=False)))
        return {**base, "body": body[: min(MAIL_BODY_CHARS, room)]}
    reply_shell = {**reply, "body": ""}
    shell = {**base, "reply_to": reply_shell}
    room = max(MIN_BODY_CHARS, limit - len(json.dumps(shell, ensure_ascii=False)))
    fitted_body = body[: min(MAIL_BODY_CHARS, room)]
    with_body = {**base, "body": fitted_body, "reply_to": reply_shell}
    reply_room = limit - len(json.dumps(with_body, ensure_ascii=False))
    reply_body = (
        ""
        if reply_room < MIN_REPLY_BODY_CHARS
        else clip_words(str(reply.get("body", "")), min(REPLY_BODY_CHARS, reply_room))
    )
    return {**base, "body": fitted_body, "reply_to": {**reply_shell, "body": reply_body}}
