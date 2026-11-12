"""사용자 규칙 저장과 조회. 옛 sender_rule은 마이그레이션에서만 사용한다."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mailmgr.core.config import ConfigStore
from mailmgr.core.store import now_utc
from mailmgr.features.triage.domain.user_rules import Condition, UserRule, validate_rule


def rule_from_data(data: dict[str, Any]) -> UserRule:
    return UserRule(
        int(data.get("id", 0)),
        data["name"].strip(),
        bool(data.get("enabled", True)),
        int(data.get("position", 0)),
        tuple(
            Condition(c["kind"], tuple(v.strip() for v in c.get("values", []))) for c in data["conditions"]
        ),
        tuple(
            Condition(c["kind"], tuple(v.strip() for v in c.get("values", [])))
            for c in data.get("exceptions", [])
        ),
        data["state"],
    )


class ConditionDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    kind: str
    values: list[str] = Field(default_factory=list)


class RuleDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(gt=0)
    name: str
    enabled: bool
    conditions: list[ConditionDocument]
    exceptions: list[ConditionDocument] = Field(default_factory=list)
    state: str
    created_at: str
    updated_at: str


class RulesDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: int = 1
    next_id: int = Field(default=1, gt=0)
    rules: list[RuleDocument] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_rules(self) -> RulesDocument:
        if self.version != 1:
            raise ValueError("지원하지 않는 규칙 파일 버전")
        ids = []
        for row in self.rules:
            validate_rule(rule_from_data(row.model_dump()))
            ids.append(row.id)
        if len(set(ids)) != len(ids) or any(i <= 0 or i >= self.next_id for i in ids):
            raise ValueError("규칙 ID는 양수·고유값이며 next_id보다 작아야 합니다")
        return self


def rules_document(config: ConfigStore) -> dict[str, Any]:
    return config.read_yaml("rules.yaml", RulesDocument)


def load_rules(config: ConfigStore) -> list[UserRule]:
    return [
        rule_from_data(dict(row, position=i)) for i, row in enumerate(rules_document(config).get("rules", []))
    ]


def save_rule(config: ConfigStore, rule: UserRule, rule_id: int | None = None) -> int:
    validate_rule(rule)

    def update(doc: dict[str, Any]) -> int:
        rows = doc.setdefault("rules", [])
        now = now_utc()
        value = asdict(rule)
        value["conditions"] = [dict(kind=c.kind, values=list(c.values)) for c in rule.conditions]
        value["exceptions"] = [dict(kind=c.kind, values=list(c.values)) for c in rule.exceptions]
        value.pop("position")
        value["updated_at"] = now
        if rule_id is not None:
            row = next((r for r in rows if r["id"] == rule_id), None)
            if row is None:
                raise LookupError("규칙을 찾을 수 없습니다")
            value["id"] = rule_id
            row.update(value)
            return rule_id
        ident = doc.get("next_id", 1)
        doc["next_id"] = ident + 1
        rows.append(dict(value, id=ident, created_at=now))
        return int(ident)

    return int(config.update_yaml("rules.yaml", update, RulesDocument))


def save_sender_rule(config: ConfigStore, sender: str, state: str) -> int:
    condition = (Condition("sender", (sender.strip().lower(),)),)
    for rule in load_rules(config):
        if (
            len(rule.conditions) == 1
            and rule.conditions[0].kind == "sender"
            and tuple(v.strip().casefold() for v in rule.conditions[0].values) == condition[0].values
            and not rule.exceptions
        ):
            from dataclasses import replace

            return save_rule(config, replace(rule, state=state), rule.id)
    rid = save_rule(config, UserRule(0, f"보낸 사람: {sender}"[:100], True, 0, condition, (), state))
    reorder_rules(config, [rid, *[r.id for r in load_rules(config) if r.id != rid]])
    return rid


def reorder_rules(config: ConfigStore, ids: list[int]) -> None:
    def update(doc: dict[str, Any]) -> None:
        rows = {r["id"]: r for r in doc.get("rules", [])}
        if len(ids) != len(rows) or set(ids) != rows.keys():
            raise ValueError("현재 규칙을 빠짐없이 한 번씩 지정하세요")
        doc["rules"] = [rows[i] for i in ids]
        for row in doc["rules"]:
            row["updated_at"] = now_utc()

    config.update_yaml("rules.yaml", update, RulesDocument)


def delete_rule(config: ConfigStore, rule_id: int) -> None:
    def update(doc: dict[str, Any]) -> None:
        rows = doc.get("rules", [])
        if not any(r["id"] == rule_id for r in rows):
            raise LookupError("규칙을 찾을 수 없습니다")
        rows[:] = [r for r in rows if r["id"] != rule_id]

    config.update_yaml("rules.yaml", update, RulesDocument)


def rule_name(config: ConfigStore, rule_id: str | None, reason: str | None = None) -> str | None:
    if rule_id and rule_id.startswith("user_rule:"):
        rule = next((r for r in load_rules(config) if str(r.id) == rule_id.partition(":")[2]), None)
        return rule.name if rule else (reason or "삭제된 등재 규칙")
    if rule_id and rule_id.startswith("sender_rule:"):
        return "보낸 사람: " + rule_id.partition(":")[2]
    return None
