"""주소록 색인(설계: design-docs/address-book-design.md 4절).

주소록(contact)·자기 서명(contact_signature)·서명 칸(signature_fields)으로 사람마다 한 줄을 만들고,
키워드(person_fts)·벡터(person_vec)로 찾는다. 색인 작업(IndexJob)이 실행 끝에 맞추고 질문 도구가 읽는다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import astuple, dataclass

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.contacts import FIELD_NAMES, SignatureFields, contact_fields, split_signature_rule
from mailmgr.core.embedding import Embedding, EmbeddingNotReady, ModelMismatch
from mailmgr.core.embedding.readiness import query_readiness_budget
from mailmgr.core.store import now_utc
from mailmgr.features.search.adapters.kiwi import Tokenizer, default_tokenizer
from mailmgr.features.search.domain.filenames import name_chunks
from mailmgr.features.search.domain.grams import gram_field
from mailmgr.features.search.filenames import filename_expression

PERSON_CANDIDATES = 20
# 색인 대상 메일: 검색 색인에 들어간 메일(등재·기록 전용). 실행 끝에는 index_source가 대상과 같다.
INDEXED_MAIL = (
    "EXISTS (SELECT 1 FROM index_source i WHERE i.owner_kind='mail' AND i.owner_key=CAST({} AS TEXT))"
)


@dataclass(frozen=True)
class PersonTarget:
    address: str
    names: tuple[str, ...]
    fields: SignatureFields
    text: str  # 벡터 입력
    input_hash: str
    past: tuple[str, ...] = ()  # 서명에 나온 예전 칸 값(키워드 색인에만)


def person_vector_text(name: str, fields: SignatureFields) -> str:
    """`이름 · 기관 · 부서 · 직함`, 빈 값은 뺀다. 주소는 넣지 않는다."""
    return " · ".join(v for v in (name, *(getattr(fields, f) for f in FIELD_NAMES)) if v)


def _has_tables(conn: sqlite3.Connection, *names: str) -> bool:
    marks = ",".join("?" for _ in names)
    found = conn.execute(f"SELECT COUNT(*) FROM sqlite_master WHERE name IN ({marks})", names).fetchone()[0]  # noqa: S608
    return int(found) == len(names)


def person_index_ready(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute("SELECT 1 FROM person_index LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        # 주소록 색인 표가 아직 없는 저장소(검색 마이그레이션 v11 전).
        return False


def signature_entries(
    conn: sqlite3.Connection,
    mail_scope: str,
    params: Sequence[object] = (),
    *,
    prefix: str = "",
    addresses: Sequence[str] | None = None,
) -> dict[str, list[tuple[SignatureFields, str | None, int]]]:
    """주소 → (칸, 쓴 시각, 메일 번호). `mail_scope`는 `{}`에 서명 메일 번호 식이 들어갈 SQL 조건이다.

    서명 칸 결과가 없으면 규칙으로 나눈다. 서명 칸 표가 없는 저장소도 규칙으로 나눈다.
    """
    joined = _has_tables(conn, "signature_fields")
    columns = "f.org,f.dept,f.title,f.sig_hash IS NOT NULL" if joined else "'','','',0"
    join = " LEFT JOIN signature_fields f ON f.sig_hash=s.sig_hash" if joined else ""
    wanted = list(addresses) if addresses is not None else None
    only = f" AND s.address IN ({','.join('?' for _ in wanted)})" if wanted is not None else ""
    names_only = f" AND address IN ({','.join('?' for _ in wanted)})" if wanted is not None else ""
    names = {
        str(a): tuple(json.loads(n or "[]"))
        for a, n in conn.execute(
            "SELECT address,names FROM contact"  # noqa: S608 - 고정 SQL, 값 바인딩
            " WHERE address IN (SELECT address FROM contact_signature)" + names_only,
            wanted or [],
        )
    }
    result: dict[str, list[tuple[SignatureFields, str | None, int]]] = {}
    for address, signature, at, mail_id, org, dept, title, stored in conn.execute(
        prefix + f"SELECT s.address,s.signature,s.last_at,s.mail_id,{columns} FROM contact_signature s{join}"  # noqa: S608
        " WHERE " + mail_scope.format("s.mail_id") + only,
        [*params, *(wanted or [])],
    ):
        fields = (
            SignatureFields(org or "", dept or "", title or "")
            if stored
            else split_signature_rule(str(signature), names.get(str(address), ()))
        )
        result.setdefault(str(address), []).append((fields, at, int(mail_id)))
    return result


def person_targets(conn: sqlite3.Connection) -> dict[str, PersonTarget]:
    """색인 대상 메일에 보낸 사람·받는 사람·참조로 나온 주소록 주소."""
    if not _has_tables(conn, "contact", "contact_signature"):
        return {}
    addresses = {
        str(row[0])
        for row in conn.execute(
            "SELECT lower(m.sender_address) FROM mail m WHERE m.sender_address IS NOT NULL AND "  # noqa: S608
            + INDEXED_MAIL.format("m.id")
            + " UNION SELECT lower(r.address) FROM recipient r WHERE r.kind IN ('to','cc')"
            " AND r.address IS NOT NULL AND " + INDEXED_MAIL.format("r.mail_id")
        )
    }
    entries = signature_entries(conn, INDEXED_MAIL)
    targets: dict[str, PersonTarget] = {}
    for address, names_json in conn.execute("SELECT address,names FROM contact ORDER BY address"):
        if address not in addresses:
            continue
        names = tuple(json.loads(names_json or "[]"))
        mine = entries.get(address, [])
        fields, _ = contact_fields(mine, names)
        name = names[0] if names else address.split("@")[0]
        text = person_vector_text(name, fields)
        current = set(astuple(fields))
        past = tuple(dict.fromkeys(v for f, _, _ in mine for v in astuple(f) if v and v not in current))
        digest = hashlib.sha256(
            json.dumps([address, names, text, past], ensure_ascii=False).encode()
        ).hexdigest()
        targets[address] = PersonTarget(address, names, fields, text, digest, past)
    return targets


def person_changes(
    conn: sqlite3.Connection, model_name: str
) -> tuple[dict[str, PersonTarget], list[PersonTarget], dict[str, sqlite3.Row]]:
    """(대상, 새로 임베딩할 사람, 기존 행). 입력 지문이 같은 사람은 다시 만들지 않는다."""
    existing = {str(r["address"]): r for r in conn.execute("SELECT * FROM person_index")}
    if any(row["embed_model"] != model_name for row in existing.values()):
        raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
    targets = person_targets(conn)
    fresh = [t for a, t in targets.items() if a not in existing or existing[a]["input_hash"] != t.input_hash]
    return targets, fresh, existing


def sync_people(
    conn: sqlite3.Connection,
    model_name: str,
    prepared: dict[str, list[float]],
    embed: Callable[[list[str]], list[list[float]]],
    tokenize: Callable[[str], str],
) -> None:
    """대상 사람 집합과 person_index를 맞춘다. 바뀐 것이 있으면 키워드 표를 통째로 다시 채운다."""
    targets, fresh, existing = person_changes(conn, model_name)
    removed = [row for address, row in existing.items() if address not in targets]
    if not fresh and not removed:
        return
    missing = [t for t in fresh if t.input_hash not in prepared]
    if missing:
        # 준비 단계 뒤에 대상이 바뀐 드문 경우만 여기서 만든다.
        vectors = embed([t.text for t in missing])
        prepared = {**prepared, **{t.input_hash: v for t, v in zip(missing, vectors, strict=True)}}
    for row in removed:
        conn.execute("DELETE FROM person_vec WHERE person_id=?", (row["id"],))
        conn.execute("DELETE FROM person_index WHERE id=?", (row["id"],))
    for target in fresh:
        old = existing.get(target.address)
        if old is not None:
            pid = int(old["id"])
            conn.execute(
                "UPDATE person_index SET input_hash=?,embed_model=?,indexed_at=? WHERE id=?",
                (target.input_hash, model_name, now_utc(), pid),
            )
            conn.execute("DELETE FROM person_vec WHERE person_id=?", (pid,))
        else:
            pid = int(
                conn.execute(
                    "INSERT INTO person_index(address,input_hash,embed_model,indexed_at) VALUES (?,?,?,?)",
                    (target.address, target.input_hash, model_name, now_utc()),
                ).lastrowid
                or 0
            )
        conn.execute(
            "INSERT INTO person_vec(person_id, embedding) VALUES (?,?)",
            (pid, sqlite_vec.serialize_float32(prepared[target.input_hash])),
        )
    # 내용 없는(contentless) FTS는 지울 때 원래 값이 필요하다. 사람 수가 작아 통째로 다시 채운다.
    conn.execute("INSERT INTO person_fts(person_fts) VALUES ('delete-all')")
    analyzer = default_tokenizer()
    ids = {str(a): int(i) for i, a in conn.execute("SELECT id,address FROM person_index")}
    for address, target in targets.items():
        local = address.split("@")[0]
        text = " ".join([*target.names, *(getattr(target.fields, f) for f in FIELD_NAMES), *target.past])
        raw = [*text.split(), local, *local.replace(".", " ").replace("_", " ").split()]
        words = " ".join(dict.fromkeys([*tokenize(text).split(), *name_chunks(text), *raw]))
        conn.execute(
            "INSERT INTO person_fts(rowid, words, grams) VALUES (?,?,?)",
            (ids[address], words, gram_field(analyzer.analyze(text))),
        )


def keyword_people(
    conn: sqlite3.Connection,
    query: str,
    *,
    tokenizer: Tokenizer | None = None,
    limit: int = PERSON_CANDIDATES,
) -> list[str]:
    """키워드가 맞은 주소를 bm25 순서로 돌려준다."""
    if limit <= 0 or not person_index_ready(conn):
        return []
    tokenizer = tokenizer or default_tokenizer()
    raw = [w for w in query.split() if w]
    parts = ['words : "' + w.replace('"', '""') + '"' for w in dict.fromkeys(raw)]
    if analyzed := filename_expression(tokenizer, query):
        parts.append(analyzed)
    expression = " OR ".join(parts)
    if not expression:
        return []
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT p.address FROM person_fts JOIN person_index p ON p.id=person_fts.rowid"
            " WHERE person_fts MATCH ? ORDER BY bm25(person_fts),p.id LIMIT ?",
            (expression, limit),
        )
    ]


def nearest_people(
    conn: sqlite3.Connection, vector: Sequence[float], *, limit: int = PERSON_CANDIDATES
) -> list[tuple[str, float]]:
    """(주소, 코사인 거리)를 가까운 순서로 돌려준다."""
    if limit <= 0 or not person_index_ready(conn):
        return []
    return [
        (str(row[0]), float(row[1]))
        for row in conn.execute(
            "SELECT p.address,v.distance FROM person_vec v JOIN person_index p ON p.id=v.person_id"
            " WHERE v.embedding MATCH ? AND k=? ORDER BY v.distance,p.id",
            (sqlite_vec.serialize_float32(list(vector)), limit),
        )
    ]


class PeopleMatcher:
    """질문 도구용 사람 찾기. 키워드와 벡터(임베딩이 준비되었을 때만)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        embedding: Embedding | None,
        *,
        tokenizer: Tokenizer | None = None,
        ready_wait: float = 15.0,
    ) -> None:
        self.conn, self.embedding, self.tokenizer, self.ready_wait = conn, embedding, tokenizer, ready_wait

    def ready(self) -> bool:
        return person_index_ready(self.conn)

    def keyword(self, query: str, *, limit: int = PERSON_CANDIDATES) -> list[str]:
        return keyword_people(self.conn, query, tokenizer=self.tokenizer, limit=limit)

    def similar(self, query: str, *, limit: int = PERSON_CANDIDATES) -> list[tuple[str, float]]:
        if self.embedding is None or not person_index_ready(self.conn):
            return []
        try:
            with query_readiness_budget(self.ready_wait):
                vector = self.embedding.encode_query(query)
        except EmbeddingNotReady:
            return []
        return nearest_people(self.conn, vector, limit=limit)
