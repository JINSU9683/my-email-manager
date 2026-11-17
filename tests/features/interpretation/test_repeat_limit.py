from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from ollama import ResponseError

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import FILES, FilesJob

from .test_recent import add_mail


@pytest.fixture
def repeat_limit_files(tmp_path: Path) -> Iterator[tuple[Store, JobRunner, str, str, list[str]]]:
    store = open_store(tmp_path)
    try:
        hashes = {str(mid): add_mail(store, mid, "2026-11-09", file=True) for mid in (1, 2)}
        assert all(hashes.values())
        # 먼저 고른 파일이 실패해야 그 뒤 파일까지 작업이 이어지는지 알 수 있다.
        bad_text = min(hashes, key=lambda text: hashes[text])
        bad_hash = hashes[bad_text]
        good_hash = hashes["2" if bad_text == "1" else "1"]
        assert bad_hash is not None and good_hash is not None
        calls: list[str] = []

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                document = next(m.content for m in input if isinstance(m, HumanMessage))
                text = document.split("\n")[1]
                calls.append(text)
                if text == bad_text:
                    raise ResponseError("prediction aborted, token repeat limit reached", status_code=500)
                return AIMessage("첨부 설명")

        gw = LlmGateway(
            MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Model(messages=iter([]))
        )
        runner = JobRunner(store, {FILES: FilesJob(store.blobs, lambda *_: "indexed", gw, batch_size=1)})
        yield store, runner, bad_hash, good_hash, calls
    finally:
        store.close()


def test_repeat_limit_on_one_file_fails_item_and_job_continues(
    repeat_limit_files: tuple[Store, JobRunner, str, str, list[str]],
) -> None:
    store, runner, bad_hash, good_hash, calls = repeat_limit_files
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    rows = store.writer.execute(
        "SELECT blob_hash, status, attempts FROM attachment_interpretation ORDER BY blob_hash"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(bad_hash, "failed", 3), (good_hash, "done", 1)]
    failures = store.writer.execute("SELECT item_ref FROM job_failure WHERE resolved=0").fetchall()
    assert [row[0] for row in failures] == [f"attachment:{bad_hash}"]
    runs = store.writer.execute("SELECT status, error FROM ai_run ORDER BY id").fetchall()
    assert [tuple(row) for row in runs] == [("failed", "ResponseError")] * 3 + [("done", None)]
    assert len(calls) == 4


def test_failed_item_not_picked_again_next_run(
    repeat_limit_files: tuple[Store, JobRunner, str, str, list[str]],
) -> None:
    store, runner, bad_hash, _, calls = repeat_limit_files
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    failed = tuple(
        store.writer.execute(
            "SELECT status, attempts, ai_run_id FROM attachment_interpretation WHERE blob_hash=?",
            (bad_hash,),
        ).fetchone()
    )
    assert failed[:2] == ("failed", 3)
    assert len(calls) == 4
    new_hash = add_mail(store, 3, "2026-11-09", file=True)
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    assert len(calls) == 5 and calls[-1] == "3"
    assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 5
    assert (
        tuple(
            store.writer.execute(
                "SELECT status, attempts, ai_run_id FROM attachment_interpretation WHERE blob_hash=?",
                (bad_hash,),
            ).fetchone()
        )
        == failed
    )
    assert (
        store.writer.execute(
            "SELECT status FROM attachment_interpretation WHERE blob_hash=?", (new_hash,)
        ).fetchone()[0]
        == "done"
    )
