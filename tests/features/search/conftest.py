from __future__ import annotations

import hashlib
import math
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS, open_eval_store, pin_embedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import current_state, set_override

BODY = "프로젝트 검토 결과를 공유합니다. 일정과 예산을 확인하시고 검토 의견을 보내 주세요."


class FakeEmbedding:
    model_name = "fake-hash-v1"
    dimension = 1024

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.unloads = 0
        self.fail_at: int | None = None

    def count_tokens(self, text: str) -> int:
        return len(text.split())

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_at == len(self.calls):
            raise RuntimeError("의도한 임베딩 실패")
        vectors = []
        for text in texts:
            raw = hashlib.shake_256(text.encode()).digest(1024)
            values = [v - 127.5 for v in raw]
            norm = math.sqrt(sum(v * v for v in values))
            vectors.append([v / norm for v in values])
        return vectors

    def encode_query(self, text: str) -> list[float]:
        return self.encode_documents([text])[0]

    def unload(self) -> None:
        self.unloads += 1

    def chunk_texts(self) -> list[str]:
        """첨부 이름 색인 입력을 뺀 메일·파일 조각 임베딩 입력."""
        return [text for call in self.calls for text in call if not text.startswith("첨부 파일 이름: ")]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = Store(tmp_path / "synthetic-data")
    store.migrate(MIGRATIONS)
    yield store
    store.close()


@pytest.fixture
def eval_db(store: Store) -> Iterator[Store]:
    with closing(open_eval_store(store.data_dir, store.config.config_dir)) as evaluation:
        yield evaluation


def add_mail(conn: sqlite3.Connection, mid: int, state: str = "indexed", body: str = BODY) -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,created_at) VALUES (?,?,'비밀 발신자','2026-01-01')",
        (mid, f"프로젝트 {mid}"),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'plain',?,'',1)",
        (mid, body),
    )
    set_override(conn, mid, state)


def add_attachment(conn: sqlite3.Connection, mid: int, key: str = "a" * 64, name: str = "일정.txt") -> None:
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,1,?,?,'file')",
        (mid, name, key),
    )
    conn.execute(
        "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
        " VALUES (?,'done','첨부 문서의 예산 검토 결과','text',1,'2026-01-01')"
        " ON CONFLICT(blob_hash) DO NOTHING",
        (key,),
    )


def indexer(store: Store, fake: FakeEmbedding, **kwargs: object) -> tuple[JobRunner, IndexJob]:
    lease = GpuLease({"embedding": fake.unload, "ollama": lambda: None})
    job = IndexJob(fake, current_state, pin_embedding, lease, **kwargs)  # type: ignore[arg-type]
    return JobRunner(store, {INDEX: job}), job


def run_index(runner: JobRunner) -> int:
    jid = runner.submit(INDEX)
    assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
    return jid
