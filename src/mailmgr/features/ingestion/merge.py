"""Persist the management thread while retaining each header-derived thread."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations

from mailmgr.core.events import MAIL_CAPTURED, MAIL_NORMALIZED, MAIL_PURGED, THREAD_INTERPRETED, publish
from mailmgr.core.store import now_utc
from mailmgr.features.ingestion.domain.quotes import is_forward_subject, normalize_subject
from mailmgr.features.ingestion.domain.same_send import Send, body_key, body_keys, unique_send

_RESTORATION_TABLES = (
    "mail",
    "mail_body",
    "recipient",
    "body_block",
    "body_image",
    "mail_marker",
    "thread_member",
    "thread_origin",
)
# 자동 합치기는 두 스레드의 가장 가까운 원본 메일끼리 이 시간 안이어야 한다(설계 2026-12-09 결정 2).
AUTOMATIC_MERGE_GAP = timedelta(hours=72)


def next_mail_id(conn: sqlite3.Connection) -> int:
    has_archive = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merged_restoration'"
    ).fetchone()
    if not has_archive:
        return int(conn.execute("SELECT COALESCE(max(id),0)+1 FROM mail").fetchone()[0])
    row = conn.execute(
        "SELECT max(COALESCE((SELECT max(id) FROM mail),0),"
        " COALESCE((SELECT max(mail_id) FROM merged_restoration),0)) + 1"
    ).fetchone()
    return int(row[0])


def representative(conn: sqlite3.Connection, thread_id: int) -> int:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_merge'").fetchone():
        return thread_id
    visited = {thread_id}
    while row := conn.execute(
        "SELECT representative_id FROM thread_merge WHERE source_id=? AND state='approved'", (thread_id,)
    ).fetchone():
        target = int(row[0])
        if target in visited:
            raise ValueError("스레드 병합 관계가 순환합니다")
        visited.add(target)
        thread_id = target
    return thread_id


def representative_mail(conn: sqlite3.Connection, mail_id: int) -> int:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merged_restoration'"
    ).fetchone():
        return mail_id
    row = conn.execute(
        "SELECT r.replacement_id FROM merged_restoration r JOIN thread_merge d ON d.id=r.merge_id"
        " JOIN mail m ON m.id=r.replacement_id WHERE r.mail_id=? AND d.state='approved'",
        (mail_id,),
    ).fetchone()
    return int(row[0]) if row else mail_id


@dataclass
class _Thread:
    id: int
    originals: dict[int, Send] = field(default_factory=dict)
    quotes: dict[int, Send] = field(default_factory=dict)
    first_quotes: set[int] = field(default_factory=set)
    people: set[str] = field(default_factory=set)
    marked_automatic: bool = False

    @property
    def start(self) -> Send:
        return min(self.originals.values(), key=lambda send: send.sent_at)

    @property
    def end(self) -> Send:
        return max(self.originals.values(), key=lambda send: send.sent_at)


def _gap(left: _Thread, right: _Thread) -> timedelta:
    """Time between the closest originals of two threads; zero when their periods overlap."""
    return max(left.start.sent_at - right.end.sent_at, right.start.sent_at - left.end.sent_at, timedelta(0))


def _read_threads(conn: sqlite3.Connection) -> dict[int, _Thread]:
    threads: dict[int, _Thread] = {}
    send_by_id: dict[int, Send] = {}
    origin: dict[int, int] = {}
    for row in conn.execute(
        "SELECT m.id, m.subject, m.sender_name, m.sender_address, m.sent_at,"
        " b.new_body_md, b.signature_md, m.is_restored, COALESCE(o.thread_id, tm.thread_id),"
        " EXISTS(SELECT 1 FROM mail_marker mm WHERE mm.mail_id=m.id)"
        " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id"
        " LEFT JOIN thread_origin o ON o.mail_id=m.id"
        " WHERE m.sent_at IS NOT NULL AND m.embedded_in_attachment_id IS NULL"
    ):
        mid, subject, name, address, sent, body, signature, restored, tid, automatic = row
        send = Send(subject, name, address, datetime.fromisoformat(sent), body, signature or "")
        send_by_id[mid] = send
        if not restored and tid is not None:
            branch = threads.setdefault(tid, _Thread(tid))
            branch.originals[mid] = send
            branch.marked_automatic |= bool(automatic)
            origin[mid] = tid
            if address:
                branch.people.add(address.casefold())

    for mid, address in conn.execute("SELECT mail_id, address FROM recipient WHERE address IS NOT NULL"):
        if mid in origin:
            threads[origin[mid]].people.add(address.casefold())
    first_seen: set[int] = set()
    for owner, target, text in conn.execute(
        "SELECT mail_id,quoted_mail_id,text_md FROM body_block WHERE kind='quote' ORDER BY mail_id,seq"
    ):
        first = owner not in first_seen
        first_seen.add(owner)
        if owner not in origin or target not in send_by_id:
            continue
        branch = threads[origin[owner]]
        # 인용한 프로그램이 서명을 뺐어도 같은 원본 인용이다(설계 2026-12-09 결정 3).
        if body_key(text) not in body_keys(send_by_id[target]):
            continue
        branch.quotes[target] = send_by_id[target]
        if first and branch.originals[owner] is branch.start:
            branch.first_quotes.add(target)
    return threads


def _links(left: _Thread, right: _Thread, originals: Mapping[int, Send]) -> tuple[dict[int, int], int, bool]:
    replacements: dict[int, int] = {}
    direct: set[int] = set()
    shared: set[str] = set()
    for source, other in ((left, right), (right, left)):
        for mid, quote in source.quotes.items():
            if mid in other.originals:
                if body_key(quote.body):
                    direct.add(mid)
                continue
            if mid in originals:
                continue
            target = unique_send(quote, originals.items())
            if target is not None and target in other.originals:
                direct.add(target)
                replacements[mid] = target
    first_match = False
    for mid, observed in left.quotes.items():
        if mid in originals:
            continue
        if mid in right.quotes:
            if body_key(observed.body):
                shared.add(body_key(observed.body))
                first_match |= mid in left.first_quotes and mid in right.first_quotes
            continue
        candidates = [(rid, send) for rid, send in right.quotes.items() if rid not in originals]
        other_id = unique_send(observed, candidates)
        if other_id is None:
            continue
        if (
            unique_send(
                right.quotes[other_id],
                ((rid, send) for rid, send in left.quotes.items() if rid not in originals),
            )
            != mid
        ):
            continue
        shared.add(body_key(observed.body))
        first_match |= (
            mid in left.first_quotes
            and other_id in right.first_quotes
            and observed.sent_at == right.quotes[other_id].sent_at
        )
        target = replacements.get(mid, replacements.get(other_id))
        if target is not None:
            replacements[mid] = replacements[other_id] = target
        else:
            preferred = min(
                (mid, other_id),
                key=lambda rid: (
                    not (left.quotes.get(rid) or right.quotes[rid]).address,
                    (left.quotes.get(rid) or right.quotes[rid]).sent_at,
                    rid,
                ),
            )
            replacements[other_id if preferred == mid else mid] = preferred
    return replacements, len(direct) + len(shared), bool(direct or first_match)


def _shared_text(left: _Thread, right: _Thread) -> bool:
    def keys(branch: _Thread) -> set[str]:
        bodies = (body_key(send.body) for send in branch.quotes.values())
        return {body for body in bodies if sum(c.isalnum() for c in body) >= 12}

    return bool(keys(left) & keys(right))


def _record(
    conn: sqlite3.Connection,
    source: int,
    target: int,
    state: str,
    basis: str,
    evidence_count: int = 0,
    duplicate_count: int = 0,
) -> int | None:
    conn.execute(
        "INSERT OR IGNORE INTO thread_merge(source_id,representative_id,state,basis,changed_at)"
        " VALUES (?,?,?,?,?)",
        (source, target, state, basis, now_utc()),
    )
    conn.execute(
        "UPDATE thread_merge SET evidence_count=?,duplicate_count=?"
        " WHERE source_id=? AND representative_id=? AND state IN ('pending','approved')",
        (evidence_count, duplicate_count, source, target),
    )
    conn.execute(
        "UPDATE thread_merge SET state='approved',changed_at=?"
        " WHERE source_id=? AND representative_id=? AND state='pending' AND ?='approved'",
        (now_utc(), source, target, state),
    )
    row = conn.execute(
        "SELECT id FROM thread_merge WHERE source_id=? AND representative_id=? AND state='approved'",
        (source, target),
    ).fetchone()
    return int(row[0]) if row else None


def _move(conn: sqlite3.Connection, source: int, target: int) -> set[int]:
    if source == target:
        return set()
    rows = conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (source,)).fetchall()
    if not rows:
        return set()
    conn.execute("UPDATE thread_member SET thread_id=? WHERE thread_id=?", (target, source))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_card'").fetchone():
        conn.execute("DELETE FROM thread_card WHERE thread_id=?", (source,))
        publish(conn, THREAD_INTERPRETED, {"thread_id": source})
    for row in rows:
        publish(conn, MAIL_NORMALIZED, {"mail_id": row[0]})
    return {source, target}


def _archive(
    conn: sqlite3.Connection, merge_id: int, old: int, new: int, delete: Callable[[int, int], None]
) -> None:
    if old == new or not conn.execute("SELECT 1 FROM mail WHERE id=? AND is_restored=1", (old,)).fetchone():
        return
    snapshot = {}
    for table in _RESTORATION_TABLES:
        key = "id" if table == "mail" else "mail_id"
        snapshot[table] = [
            dict(row)
            for row in conn.execute(f"SELECT * FROM {table} WHERE {key}=?", (old,))  # noqa: S608
        ]
    snapshot["citations"] = [
        dict(row)
        for row in conn.execute(
            "SELECT mail_id,seq,quote_header,text_md FROM body_block WHERE quoted_mail_id=?", (old,)
        )
    ]
    snapshot["parents"] = [
        dict(row) for row in conn.execute("SELECT mail_id FROM thread_member WHERE parent_mail_id=?", (old,))
    ]
    conn.execute(
        "INSERT INTO merged_restoration VALUES (?,?,?,?,?)",
        (old, merge_id, new, snapshot["mail"][0]["restored_key"], json.dumps(snapshot)),
    )
    conn.execute("UPDATE body_block SET quoted_mail_id=? WHERE quoted_mail_id=?", (new, old))
    conn.execute(
        "UPDATE thread_member SET parent_mail_id=CASE WHEN mail_id=? THEN NULL ELSE ? END"
        " WHERE parent_mail_id=?",
        (new, new, old),
    )
    for owner in {row["mail_id"] for row in snapshot["citations"]}:
        publish(conn, MAIL_NORMALIZED, {"mail_id": owner})
    delete(old, new)


def _retire_same_key_derivations(conn: sqlite3.Connection) -> set[int]:
    """같은 대화 키의 전달 파생 스레드를 관리 스레드로 묶던 예전 기록(basis='derived')을 정리한다.

    지금 정규화는 같은 키의 전달을 원래 분류에서도 한 스레드로 두므로 이런 기록을 새로 만들지 않는다.
    예전 판으로 정규화된 파생 스레드는 아직 원래 분류(`thread_origin`)가 남아 있는 동안 기록대로 묶어 두고,
    재정규화로 구성원이 원래 스레드로 돌아와 비게 되면 남은 소속을 대표로 옮긴 뒤 기록을 지운다.
    그 스레드를 대표로 삼던 다른 병합은 같은 대표를 가리키게 한다.
    """
    changed: set[int] = set()
    for merge_id, source, target in conn.execute(
        "SELECT id,source_id,representative_id FROM thread_merge d WHERE basis='derived'"
        " AND NOT EXISTS(SELECT 1 FROM thread_origin o WHERE o.thread_id=d.source_id) ORDER BY id"
    ).fetchall():
        conn.execute(
            "UPDATE OR IGNORE thread_merge SET representative_id=? WHERE representative_id=?",
            (target, source),
        )
        changed |= _move(conn, source, target)
        conn.execute("DELETE FROM thread_merge_history WHERE merge_id=?", (merge_id,))
        conn.execute("DELETE FROM thread_merge WHERE id=?", (merge_id,))
        changed.add(source)
    return changed


@dataclass(frozen=True)
class _TitleGroup:
    """같은 제목의 스레드(번호 순)와, 근거가 있는 짝의 `_links` 결과."""

    ordered: list[_Thread]
    by_pair: dict[tuple[int, int], tuple[dict[int, int], int, bool]]
    degrees: Counter[int]


@dataclass(frozen=True)
class MergeEvidence:
    """합치기 근거. `stamp`가 그대로면 근거를 읽은 뒤 본문·인용·구성원이 바뀌지 않았다."""

    stamp: int
    groups: list[_TitleGroup]


def evidence_stamp(conn: sqlite3.Connection) -> int:
    """근거의 입력이 마지막으로 바뀐 사건. 정규화·합치기·되돌리기는 모두 이 사건을 함께 저장한다."""
    row = conn.execute(
        "SELECT id FROM event WHERE type IN (?,?,?) ORDER BY id DESC LIMIT 1",
        (MAIL_CAPTURED, MAIL_NORMALIZED, MAIL_PURGED),
    ).fetchone()
    return int(row[0]) if row else 0


def find_evidence(conn: sqlite3.Connection) -> MergeEvidence:
    """모든 스레드를 읽어 합칠 근거를 찾는다. 읽기만 하므로 쓰기 트랜잭션 밖에서 부를 수 있다.

    근거는 원래 분류(`thread_origin`, 없으면 지금 구성원)로 읽는다. `reconcile`이 근거를 쓰기 전에 하는 분류
    기록과 옛 파생 기록 정리는 이 값을 바꾸지 않으므로 미리 찾아도 결과가 같다.
    """
    stamp = evidence_stamp(conn)
    threads = _read_threads(conn)
    originals = {mid: send for branch in threads.values() for mid, send in branch.originals.items()}
    titles: dict[str, list[_Thread]] = defaultdict(list)
    for branch in threads.values():
        title = normalize_subject(branch.start.subject)
        if title:
            titles[title].append(branch)
    groups = []
    for group in titles.values():
        ordered = sorted(group, key=lambda branch: branch.id)
        by_pair = {}
        degrees: Counter[int] = Counter()
        for left, right in combinations(ordered, 2):
            if not (left.quotes or right.quotes):
                continue
            candidate_evidence = _links(left, right, originals)
            if candidate_evidence[1] or _shared_text(left, right):
                by_pair[left.id, right.id] = candidate_evidence
                degrees.update((left.id, right.id))
        if by_pair:
            groups.append(_TitleGroup(ordered, by_pair, degrees))
    return MergeEvidence(stamp, groups)


def reconcile(
    conn: sqlite3.Connection,
    recompute: Callable[[int], None],
    delete: Callable[[int, int], None],
    evidence: MergeEvidence | None = None,
) -> None:
    """근거대로 합치기를 기록·적용한다. 미리 찾은 `evidence`는 `stamp`가 그대로일 때만 넘긴다."""
    conn.execute(
        "INSERT OR IGNORE INTO thread_origin SELECT tm.mail_id,tm.thread_id,t.derived_from_mail_id"
        " FROM thread_member tm JOIN thread t ON t.id=tm.thread_id"
    )
    changed = _retire_same_key_derivations(conn)
    for group in (evidence or find_evidence(conn)).groups:
        ordered, evidence_by_pair, degrees = group.ordered, group.by_pair, group.degrees
        for index, left in enumerate(ordered):
            for right in ordered[index + 1 :]:
                if (links := evidence_by_pair.get((left.id, right.id))) is None:
                    continue
                if representative(conn, left.id) == representative(conn, right.id):
                    current = conn.execute(
                        "SELECT id FROM thread_merge WHERE source_id=? AND representative_id=?"
                        " AND state='approved' AND basis!='derived'",
                        (right.id, left.id),
                    ).fetchone()
                    if current:
                        replacements, _, _ = links
                        for old, new in replacements.items():
                            _archive(conn, current[0], old, new, delete)
                    continue
                replacements, count, continuation = links
                if any(is_forward_subject(branch.start.subject) for branch in (left, right)):
                    continue
                union = left.people | right.people
                automatic = (
                    (count >= 2 or continuation)
                    and degrees[left.id] == degrees[right.id] == 1
                    and bool(union)
                    and len(left.people & right.people) / len(union) >= 0.5
                    and _gap(left, right) <= AUTOMATIC_MERGE_GAP
                    and not (left.marked_automatic or right.marked_automatic)
                    and representative(conn, left.id) == left.id
                    and representative(conn, right.id) == right.id
                )
                merge_id = _record(
                    conn,
                    right.id,
                    left.id,
                    "approved" if automatic else "pending",
                    "quotes",
                    evidence_count=count,
                    duplicate_count=len(replacements),
                )
                if merge_id:
                    changed |= _move(conn, right.id, left.id)
                    for old, new in replacements.items():
                        _archive(conn, merge_id, old, new, delete)
    for source, target in conn.execute(
        "SELECT source_id,representative_id FROM thread_merge WHERE state='approved'"
    ).fetchall():
        changed |= _move(conn, source, representative(conn, target))
    for tid in sorted(changed):
        recompute(tid)


def change_merge(
    conn: sqlite3.Connection,
    merge_id: int,
    action: str,
    recompute: Callable[[int], None],
    delete: Callable[[int, int], None],
) -> None:
    row = conn.execute("SELECT * FROM thread_merge WHERE id=? AND basis!='derived'", (merge_id,)).fetchone()
    if row is None:
        raise LookupError("스레드 병합 요청을 찾을 수 없습니다")
    source, target = row["source_id"], row["representative_id"]
    if action in ("approved", "rejected") and row["state"] == "pending":
        if action == "approved":
            if representative(conn, source) != source or representative(conn, target) != target:
                raise ValueError("스레드 소속이 바뀌었습니다. 요청을 다시 확인해 주세요")
            threads = _read_threads(conn)
            if source not in threads or target not in threads:
                raise ValueError("검토할 메일을 찾을 수 없습니다")
            originals = {mid: send for branch in threads.values() for mid, send in branch.originals.items()}
            replacements, count, _ = _links(threads[target], threads[source], originals)
            if not count and not _shared_text(threads[source], threads[target]):
                raise ValueError("병합 근거가 더 이상 남아 있지 않습니다")
            _move(conn, source, target)
            for old, new in replacements.items():
                _archive(conn, merge_id, old, new, delete)
    elif action == "undone" and row["state"] == "approved":
        if representative(conn, target) != target:
            raise ValueError("이후 병합부터 먼저 취소해 주세요")
        _undo(conn, merge_id, source, target)
    else:
        raise ValueError("현재 상태에서는 요청을 적용할 수 없습니다")
    conn.execute("UPDATE thread_merge SET state=?,changed_at=? WHERE id=?", (action, now_utc(), merge_id))
    for tid in (source, target):
        recompute(tid)


def _undo(conn: sqlite3.Connection, merge_id: int, source: int, target: int) -> None:
    for old, new, serialized in conn.execute(
        "SELECT mail_id,replacement_id,snapshot FROM merged_restoration WHERE merge_id=?", (merge_id,)
    ).fetchall():
        snapshot = json.loads(serialized)
        for table in _RESTORATION_TABLES:
            for row in snapshot[table]:
                if table in {"recipient", "body_block"}:
                    row.pop("id", None)
                if (
                    table == "thread_member"
                    and row["parent_mail_id"] is not None
                    and not conn.execute("SELECT 1 FROM mail WHERE id=?", (row["parent_mail_id"],)).fetchone()
                ):
                    row["parent_mail_id"] = None
                cols = ",".join(row)
                marks = ",".join("?" for _ in row)
                conn.execute(
                    f"INSERT INTO {table}({cols}) VALUES ({marks})",  # noqa: S608
                    tuple(row.values()),
                )
        for quote in snapshot["citations"]:
            conn.execute(
                "UPDATE body_block SET quoted_mail_id=? WHERE mail_id=? AND seq=?"
                " AND quote_header IS ? AND text_md=? AND quoted_mail_id=?",
                (old, quote["mail_id"], quote["seq"], quote["quote_header"], quote["text_md"], new),
            )
            publish(conn, MAIL_NORMALIZED, {"mail_id": quote["mail_id"]})
            changed = conn.execute(
                "UPDATE body_block SET quoted_mail_id=? WHERE kind='quote' AND quoted_mail_id=?"
                " AND quote_header IS ? AND text_md=?"
                " AND mail_id IN (SELECT mail_id FROM thread_origin WHERE thread_id=?)"
                " RETURNING mail_id",
                (old, new, quote["quote_header"], quote["text_md"], source),
            ).fetchall()
            for (owner,) in changed:
                publish(conn, MAIL_NORMALIZED, {"mail_id": owner})
        for parent in snapshot["parents"]:
            conn.execute(
                "UPDATE thread_member SET parent_mail_id=? WHERE mail_id=? AND parent_mail_id=?",
                (old, parent["mail_id"], new),
            )
        publish(conn, MAIL_NORMALIZED, {"mail_id": old})
    conn.execute("DELETE FROM merged_restoration WHERE merge_id=?", (merge_id,))
    for (mid,) in conn.execute("SELECT mail_id FROM thread_origin WHERE thread_id=?", (source,)).fetchall():
        conn.execute(
            "UPDATE thread_member SET thread_id=? WHERE mail_id=? AND thread_id=?", (source, mid, target)
        )
        publish(conn, MAIL_NORMALIZED, {"mail_id": mid})
