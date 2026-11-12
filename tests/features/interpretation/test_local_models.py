from __future__ import annotations

import json
import os

import pytest

from mailmgr.app.assembly import interpretation_exists, okf_blob_text, release_model
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    FILES,
    MAIL_STAGE,
    MAILS,
    VISION_STAGE,
    FilesJob,
    MailsJob,
    mail_files,
)
from mailmgr.features.triage.domain.rules import MailFacts, parse_llm_reply
from mailmgr.features.triage.service import LLM_STAGE, gateway_classifier

pytestmark = pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_LLM") != "1", reason="실제 로컬 모델 시험은 MAILMGR_TEST_LLM=1일 때만"
)


def test_local_layered_mail_pipeline(extracted_store: Store) -> None:
    """샘플 PST 사본의 메일·스캔을 해석하고 기존 비전·설명 품질 기준도 유지한다."""
    store, conn = extracted_store, extracted_store.writer
    candidates = []
    for r in conn.execute(
        "SELECT m.id, b.new_body_md FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " WHERE m.is_restored=0 ORDER BY m.id"
    ):
        refs = mail_files(conn, r[0], r[1])
        if not any(ref.kind == "image" and f"img:{ref.blob_hash}" in r[1] for ref in refs):
            continue
        texts = [
            conn.execute(
                "SELECT status, text_md FROM attachment_text WHERE blob_hash=?", (ref.blob_hash,)
            ).fetchone()
            for ref in refs
            if ref.kind == "attachment"
        ]
        if not texts or not all(t and t[0] == "done" and t[1] for t in texts):
            continue
        candidates.append((len(refs), sum(len(t[1]) for t in texts), int(r[0])))
    assert candidates, "이미지와 규칙 첨부 텍스트가 함께 있는 샘플 메일이 필요하다"
    mid = min(candidates)[2]
    other = next(
        int(r[0])
        for r in conn.execute(
            "SELECT m.id FROM mail m JOIN mail_body b ON b.mail_id=m.id WHERE m.is_restored=0"
            " AND length(b.new_body_md)>100 AND NOT EXISTS (SELECT 1 FROM attachment a WHERE a.mail_id=m.id)"
            " AND NOT EXISTS (SELECT 1 FROM body_image i WHERE i.mail_id=m.id) ORDER BY m.id"
        )
        if int(r[0]) != mid
    )
    scan_mail = int(
        conn.execute(
            "SELECT a.mail_id FROM attachment a JOIN attachment_text t ON t.blob_hash=a.blob_hash"
            " WHERE t.status='no_text_layer' ORDER BY a.mail_id LIMIT 1"
        ).fetchone()[0]
    )
    selected = {mid, other, scan_mail}
    assert len(selected) == 3
    images = {ref.blob_hash for m in selected for ref in mail_files(conn, m, "") if ref.kind == "image"}
    for _, _, candidate in sorted(candidates):
        if len(images) >= 3:
            break
        refs = mail_files(conn, candidate, "")
        new_images = {ref.blob_hash for ref in refs if ref.kind == "image"} - images
        if new_images:
            selected.add(candidate)
            images.update(new_images)
    assert len(images) >= 3

    def state(c: object, m: int) -> str:
        return "indexed" if m in selected else "excluded"

    root = store.data_dir / "okf"
    with store.batch() as c:
        pass  # Defaults no longer need database registration.
    gw = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs")
    runner = JobRunner(
        store,
        {
            FILES: FilesJob(store.blobs, state, gw, release_model),
            MAILS: MailsJob(root, state, gw, release_model),
            OKF_RENDER: OkfRenderJob(root, state, okf_blob_text, interpretation_exists=interpretation_exists),
        },
    )
    try:
        # 등재 판정도 같은 ChatOllama·형식 검증·재시도 경로를 실제로 확인한다.
        with store.batch() as c:
            row = c.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone()
            body = c.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (mid,)).fetchone()[0]
            reply, _ = gateway_classifier(gw)(
                c, MailFacts(row["sender_name"], row["sender_address"], row["subject"], 1, True, [], body)
            )
            assert parse_llm_reply(reply).state in {"indexed", "record_only", "excluded"}
            release_model(c, LLM_STAGE)
        for kind in (OKF_RENDER, FILES, MAILS, OKF_RENDER):
            assert runner.run(runner.submit(kind)) == JobState.DONE
        failed = conn.execute(
            "SELECT mail_id, status FROM mail_interpretation WHERE status!='done'"
        ).fetchall()
        assert not failed, [dict(r) for r in failed]
        assert conn.execute("SELECT count(*) FROM mail_interpretation").fetchone()[0] == len(selected)
        assert conn.execute("SELECT count(*) FROM image_text WHERE status!='done'").fetchone()[0] == 0
        assert (
            conn.execute("SELECT count(*) FROM attachment_interpretation WHERE status!='done'").fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT count(*) FROM file_relation WHERE status!='done' OR relation=''").fetchone()[
                0
            ]
            == 0
        )
        assert (
            conn.execute("SELECT count(*) FROM attachment_interpretation WHERE scan_text!=''").fetchone()[0]
            > 0
        )
        assert conn.execute("SELECT count(*) FROM attachment_text WHERE extractor='vlm'").fetchone()[0] == 0
        for result in conn.execute("SELECT description FROM attachment_interpretation"):
            assert 40 <= len(result[0]) <= 1200
            assert sum("가" <= char <= "힣" for char in result[0]) > 20
        original = next(root.glob(f"mails/*/m-{mid:06d}.md"))
        attachment = next(original.parent.glob(f"m-{mid:06d}.a*.md"))
        interpretation = root / f"ai/mails/{original.parent.name}/{original.name}"
        runs = [dict(r) for r in conn.execute("SELECT * FROM ai_run ORDER BY id")]
        report = store.data_dir.parent / "local-model-evidence.md"
        content = f"샘플 메일 ID: {sorted(selected)}\n\n데이터 경로: {store.data_dir}\n\n"
        for path in (original, attachment, interpretation):
            content += f"## {path}\n\n````markdown\n{path.read_text('utf-8')}\n````\n\n"
        content += "## ai_run\n\n```json\n" + json.dumps(runs, ensure_ascii=False, indent=2) + "\n```\n"
        report.write_text(content, encoding="utf-8")
        print(f"\nLOCAL_MODEL_EVIDENCE={report}\nDATA_DIR={store.data_dir}")
        print(content)
    finally:
        with store.batch() as c:
            for stage in (VISION_STAGE, DESCRIPTION_STAGE, MAIL_STAGE):
                release_model(c, stage)
