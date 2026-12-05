"""인용 파서 기준선: 저장된 원본을 지금 파서로 다시 읽은 조각 요약과 두 요약의 차이.

파서를 크게 고칠 때(2026-12-05 인용 파서 일반화 계획) 단계마다 결과가 어떻게 바뀌었는지 메일·인용 단위로 본다.
DB와 파일 보관소에는 쓰지 않는다. 기본 요약에는 메일 글·이름·주소·제목을 넣지 않고 해시와 개수만 둔다.
그래서 회사 PC에서 만든 요약도 메일 내용 없이 비교할 수 있다. 합성 자료를 사람이 볼 때만 `with_text`를 쓴다.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable, Iterator
from typing import Any

from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.domain.header_status import absent_fields
from mailmgr.features.ingestion.domain.quotes import QuoteHeader, Segment, missing_fields
from mailmgr.features.ingestion.normalize import Normalizer

# 원본에서 다시 읽을 메일: 복원 메일은 원본이 없다.
TARGETS = "SELECT id FROM mail WHERE is_restored = 0 ORDER BY id"
CHANGE_KINDS = (
    "fixed",
    "broken",
    "mixed",
    "quote_count",
    "header_other",
    "text_only",
    "error_fixed",
    "error_new",
)


def _digest(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _header(
    header: QuoteHeader | None,
    with_text: bool,
    body: str = "",
    before: str = "",
    *,
    header_absent: bool = False,
) -> dict[str, Any]:
    absent = absent_fields(header, body, before, header_absent=header_absent)
    if header is None:
        header = QuoteHeader(raw="")
    out: dict[str, Any] = {
        "missing": missing_fields(header),
        "sent": header.sent_local.isoformat() if header.sent_local else None,
        "offset": header.sent_offset,
        "sender": _digest(header.sender_address or header.sender_name),
        "subject": _digest(header.subject),
        "to": len(header.to),
        "cc": len(header.cc),
        "raw": _digest(header.raw) if header.raw else None,
        "raw_lines": len([line for line in header.raw.splitlines() if line.strip()]),
    }
    if absent:
        out["absent"] = absent  # 빠진 항목 가운데 원본에 없는 것(파싱 실패에서 뺀다)
    if with_text:
        out.update(
            sender_name=header.sender_name,
            sender_address=header.sender_address,
            subject=header.subject,
            raw=header.raw,
        )
    return out


def _segment(seg: Segment, with_text: bool, before: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"kind": seg.kind, "hash": _digest(seg.text), "chars": len(seg.text)}
    if seg.kind == "quote":
        out["header"] = _header(seg.header, with_text, seg.text, before, header_absent=seg.header_absent)
    if with_text:
        out["text"] = seg.text
    return out


def snapshot_mail(norm: Normalizer, mail_id: int, *, with_text: bool = False) -> dict[str, Any]:
    """메일 한 통의 조각 요약. 원본을 읽지 못하면 `error`에 예외 종류만 남긴다."""
    row = norm.conn.execute("SELECT internet_message_id FROM mail WHERE id = ?", (mail_id,)).fetchone()
    key = (row["internet_message_id"] if row is not None else None) or f"mail:{mail_id}"
    try:
        _, segments = norm.inspect_source(mail_id)
    except Exception as error:  # 한 통의 실패로 전체 요약을 멈추지 않는다
        return {"mail_id": mail_id, "key": key, "error": type(error).__name__, "segments": []}
    return {
        "mail_id": mail_id,
        "key": key,
        "error": None,
        "segments": [
            _segment(seg, with_text, segments[k - 1].text if k else "") for k, seg in enumerate(segments)
        ],
    }


def snapshot_mails(
    conn: sqlite3.Connection, blobs: BlobStore, *, with_text: bool = False
) -> Iterator[dict[str, Any]]:
    norm = Normalizer(conn, blobs)
    for (mail_id,) in conn.execute(TARGETS).fetchall():
        yield snapshot_mail(norm, int(mail_id), with_text=with_text)


def _quotes(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [seg for seg in row["segments"] if seg["kind"] == "quote"]


def _old_absent(header: dict[str, Any]) -> set[str]:
    return {"sent"} if header.get("sent_absent") and "sender" not in header["missing"] else set()


def _failures(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """파싱 실패 목록과 같은 기준: 보낸 사람이나 보낸 시각을 읽지 못한 인용.

    원본에 없는 항목은 빠진 것으로 세지 않는다(옛 요약의 `sent_absent`는 보낸 시각이 원본에 없음으로 읽는다).
    """
    counts = dict.fromkeys(("total", "sender", "sent", "to"), 0)
    for row in rows:
        for quote in _quotes(row):
            header = quote["header"]
            missing = set(header["missing"]) - set(header.get("absent", ())) - _old_absent(header)
            if not missing & {"sender", "sent"}:
                continue
            counts["total"] += 1
            for key in missing:
                counts[key] += 1
    return counts


def _found(header: dict[str, Any]) -> set[str]:
    return {"sender", "sent", "to"} - set(header["missing"])


def _classify(base: dict[str, Any], new: dict[str, Any]) -> str | None:
    if base["error"] and not new["error"]:
        return "error_fixed"
    if new["error"] and not base["error"]:
        return "error_new"
    old_quotes, new_quotes = _quotes(base), _quotes(new)
    if len(old_quotes) != len(new_quotes):
        return "quote_count"
    gained = lost = False
    for old, cur in zip(old_quotes, new_quotes, strict=True):
        before, after = _found(old["header"]), _found(cur["header"])
        gained |= bool(after - before)
        lost |= bool(before - after)
    if gained and lost:
        return "mixed"
    if gained:
        return "fixed"
    if lost:
        return "broken"
    if [q["header"] for q in old_quotes] != [q["header"] for q in new_quotes]:
        return "header_other"
    if [(s["kind"], s["hash"]) for s in base["segments"]] != [
        (s["kind"], s["hash"]) for s in new["segments"]
    ]:
        return "text_only"
    return None


def diff_snapshots(base: Iterable[dict[str, Any]], new: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """두 요약을 메일 키(Message-ID, 없으면 메일 번호)로 맞춰 바뀐 모양별 메일 목록을 낸다.

    - fixed: 어떤 인용이 머리 항목(보낸 사람·보낸 시각·받는 사람)을 새로 읽음, 잃은 것은 없음
    - broken: 잃기만 함. mixed: 얻고 잃음
    - quote_count: 인용 수가 바뀜(갈림·합쳐짐·새로 잘림·본문으로 돌아감)
    - header_other: 항목 유무는 같고 값(시각·제목 해시 등)이 바뀜
    - text_only: 머리는 같고 조각 글만 바뀜
    """
    old = {row["key"]: row for row in base}
    cur = {row["key"]: row for row in new}
    common = [key for key in old if key in cur]
    changed: dict[str, list[str]] = {kind: [] for kind in CHANGE_KINDS}
    unchanged = 0
    for key in common:
        kind = _classify(old[key], cur[key])
        if kind is None:
            unchanged += 1
        else:
            changed[kind].append(key)
    return {
        "mails": {
            "base": len(old),
            "new": len(cur),
            "common": len(common),
            "only_base": len(old.keys() - cur.keys()),
            "only_new": len(cur.keys() - old.keys()),
        },
        "quotes": {
            "base": sum(len(_quotes(r)) for r in old.values()),
            "new": sum(len(_quotes(r)) for r in cur.values()),
        },
        "failures": {"base": _failures(old.values()), "new": _failures(cur.values())},
        "changed": changed,
        "unchanged": unchanged,
    }
