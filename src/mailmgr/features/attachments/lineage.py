"""등재·기록 전용 메일의 일반 첨부 전체에서 규칙 기반 문서 계보를 갱신한다."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any, cast

from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.features.attachments.domain.lineage import FileFact, families, split_name
from mailmgr.features.attachments.domain.rules import kind_of
from mailmgr.features.attachments.service import ELIGIBLE, MailState

LINEAGE = "attachments.lineage"


def _files(conn: sqlite3.Connection, state: MailState) -> tuple[list[FileFact], dict[str, str]]:
    facts: dict[str, FileFact] = {}
    names: dict[str, str] = {}
    eligible: dict[int, bool] = {}
    for row in conn.execute(
        "SELECT a.blob_hash,a.filename,a.mime,m.id,COALESCE(m.sent_at,'') AS sent_at,"
        " COALESCE(m.sender_address,'') AS sender,tm.thread_id"
        " FROM attachment a JOIN mail m ON m.id=a.mail_id"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id"
        " WHERE a.blob_hash IS NOT NULL AND a.is_inline=0"
        " AND a.filename IS NOT NULL AND TRIM(a.filename)<>''"
        " AND NOT EXISTS (SELECT 1 FROM body_image bi"
        " WHERE bi.mail_id=a.mail_id AND bi.blob_hash=a.blob_hash)"
        " ORDER BY COALESCE(m.sent_at,''),m.id,a.ordinal"
    ):
        mid = int(row["id"])
        if mid not in eligible:
            eligible[mid] = state(conn, mid) in ELIGIBLE
        if not eligible[mid] or kind_of(row["filename"], row["mime"]) == "image":
            continue
        parts = split_name(row["filename"])
        if not parts.stem:
            continue
        digest = str(row["blob_hash"])
        threads = frozenset({int(row["thread_id"])}) if row["thread_id"] is not None else frozenset()
        if digest in facts:
            previous = facts[digest]
            facts[digest] = replace(previous, threads=previous.threads | threads)
        else:
            facts[digest] = FileFact(
                digest,
                parts.stem,
                parts.label,
                parts.ext_group,
                threads,
                mid,
                row["sent_at"],
                row["sender"],
                None,
            )
            names[digest] = row["filename"]
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for file in facts.values():
        groups[file.stem, file.ext_group].append(file.blob_hash)
    candidates = [digest for group in groups.values() if len(group) > 1 for digest in group]
    for start in range(0, len(candidates), 500):
        chunk = candidates[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT blob_hash,text_md FROM attachment_text WHERE status='done' AND blob_hash IN ("  # noqa: S608
            + marks
            + ")",
            chunk,
        ):
            digest = str(row["blob_hash"])
            facts[digest] = replace(facts[digest], words=frozenset(row["text_md"].split()))
    return list(facts.values()), names


class LineageJob:
    kind = LINEAGE

    def __init__(self, mail_state: MailState) -> None:
        self.mail_state = mail_state

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        # 물결은 메일별 완료 기록을 쓰지 않는 이 작업의 읽기 범위를 제한하지 않는다.
        conn = ctx.conn
        files, names = _files(conn, self.mail_state)
        computed = families(files)
        old_families = {int(r["id"]): r for r in conn.execute("SELECT * FROM doc_family")}
        old_versions = {str(r["blob_hash"]): r for r in conn.execute("SELECT * FROM doc_version")}
        wanted = {v.blob_hash for family in computed for v in family.versions}
        for digest in old_versions.keys() - wanted:
            conn.execute("DELETE FROM doc_version WHERE blob_hash=?", (digest,))
        used: set[int] = set()
        for family in computed:
            # 같은 구성원이 남아 있으면 기존 번호를 유지한다. 분리·병합도 해시의 소속만 바꾼다.
            overlaps = Counter(
                int(old_versions[v.blob_hash]["family_id"])
                for v in family.versions
                if v.blob_hash in old_versions
            )
            available = [fid for fid in overlaps if fid not in used]
            name = names[family.versions[-1].blob_hash]
            values = (family.stem, family.ext_group, name)
            if available:
                fid = min(available, key=lambda i: (-overlaps[i], i))
                old = old_families[fid]
                if tuple(old[k] for k in ("stem", "ext_group", "name")) != values:
                    conn.execute("UPDATE doc_family SET stem=?,ext_group=?,name=? WHERE id=?", (*values, fid))
            else:
                inserted = conn.execute("INSERT INTO doc_family(stem,ext_group,name) VALUES (?,?,?)", values)
                fid = cast(int, inserted.lastrowid)
            used.add(fid)
            for version in family.versions:
                data = (
                    fid,
                    version.label,
                    version.ordinal,
                    version.first_mail_id,
                    version.first_sent_at,
                    int(version.is_latest),
                )
                previous = old_versions.get(version.blob_hash)
                if previous is None:
                    conn.execute(
                        "INSERT INTO doc_version(blob_hash,family_id,label,ordinal,first_mail_id,"
                        "first_sent_at,is_latest) VALUES (?,?,?,?,?,?,?)",
                        (version.blob_hash, *data),
                    )
                elif (
                    tuple(
                        previous[k]
                        for k in (
                            "family_id",
                            "label",
                            "ordinal",
                            "first_mail_id",
                            "first_sent_at",
                            "is_latest",
                        )
                    )
                    != data
                ):
                    conn.execute(
                        "UPDATE doc_version SET family_id=?,label=?,ordinal=?,first_mail_id=?,"
                        "first_sent_at=?,is_latest=? WHERE blob_hash=?",
                        (*data, version.blob_hash),
                    )
        for fid in old_families.keys() - used:
            conn.execute("DELETE FROM doc_family WHERE id=?", (fid,))
        return BatchResult(None, len(files), True, total=len(files), remaining=0)
