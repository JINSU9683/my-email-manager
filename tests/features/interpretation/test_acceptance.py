from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from mailmgr.app.assembly import open_store
from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import (
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    StageConfig,
    save_endpoint,
    save_stage,
)
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    FILES,
    VISION_STAGE,
    FilesJob,
)


@pytest.mark.parametrize("kind", list(EndpointKind))
@pytest.mark.parametrize("file_kind", ["image", "attachment"])
def test_company_file_content_is_blocked_before_provider_creation(
    tmp_path: Path, kind: EndpointKind, file_kind: str
) -> None:
    """첨부 수용 기준: 회사 메일의 첨부·이미지는 공용 API와 codex exec로 전송되지 않는다."""
    store = open_store(tmp_path / "data")
    try:
        with store.batch() as conn:
            save_endpoint(
                default_config_store(),
                Endpoint("external", kind, "https://example.invalid", frozenset({DataClass.PUBLIC})),
            )
            stage = VISION_STAGE if file_kind == "image" else DESCRIPTION_STAGE
            save_stage(default_config_store(), StageConfig(stage, "external", "synthetic-model"))
            conn.execute("INSERT INTO mail(id,subject,created_at) VALUES (1,'합성 메일','now')")
            if file_kind == "image":
                stream = io.BytesIO()
                Image.new("RGB", (100, 100), "white").save(stream, format="PNG")
                key = store.blobs.put(stream.getvalue())
                conn.execute("INSERT INTO body_image VALUES (1,1,?,'cid')", (key,))
                conn.execute("INSERT INTO image VALUES (?,'ok',100,100,0)", (key,))
            else:
                key = store.blobs.put(b"synthetic-company-attachment")
                conn.execute(
                    "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                    " VALUES (1,1,'synthetic.txt',?,'file')",
                    (key,),
                )
                conn.execute(
                    "INSERT INTO attachment_text"
                    "(blob_hash,status,text_md,extractor,extractor_version,created_at)"
                    " VALUES (?,'done','회사 기밀 합성 자료','text',1,'now')",
                    (key,),
                )

        def forbidden(*args: object) -> None:
            pytest.fail("차단된 데이터로 provider 객체를 만들면 안 된다")

        logs = tmp_path / "logs"
        gateway = LlmGateway(MemoryCredentialStore(), logs, forbidden)  # type: ignore[arg-type]
        runner = JobRunner(store, {FILES: FilesJob(store.blobs, lambda *_: "indexed", gateway)})
        assert runner.run(runner.submit(FILES)) == JobState.DONE
        lines = (logs / "llm-blocked.jsonl").read_text("utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["stage"] == stage and record["endpoint"] == "external"
        assert record["data_class"] == "company_mail"
        assert "기밀" not in lines[0] and "base64" not in lines[0]
        assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 1
    finally:
        store.close()
