from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import MIGRATIONS, interpretation_exists, okf_blob_text
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.markdown.documents import clean, extension
from mailmgr.core.store import Store
from mailmgr.features.ingestion.okf import FORMAT_VERSION, OKF_RENDER, OkfRenderJob, OkfWriter
from mailmgr.features.interpretation.domain.rules import parse_mail_reply, summary_rule
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    FILES,
    IMAGE_SUMMARY_STAGE,
    MAIL_STAGE,
    MAILS,
    VISION_STAGE,
    FilesJob,
    MailsJob,
    mail_files,
    mail_input,
    retry,
)
from mailmgr.features.triage.service import current_state, set_override

SUMMARY = "모델 요약: 측정 결과를 공유하고 검토를 요청한다."
DESCRIPTION = "모델 첨부 설명: 측정 결과와 기준값을 담은 문서다."
VISION = "글자 10kHz\n설명: 모델 그림 설명: 측정 화면이다."
QUOTED_HASH = "a" * 64
QUOTED_RELATION = "인용 부분에 다시 실린 이미지"


class FakeModels:
    def __init__(self, vision: str = VISION, mail: str | None = None) -> None:
        self.vision, self.mail = vision, mail
        self.calls: list[str] = []
        self.mail_inputs: list[dict[str, Any]] = []

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                owner.calls.append(st.stage)
                if st.stage == VISION_STAGE:
                    return AIMessage(owner.vision)
                if st.stage == DESCRIPTION_STAGE:
                    return AIMessage(DESCRIPTION)
                if st.stage == IMAGE_SUMMARY_STAGE:
                    return AIMessage("측정 화면의 주파수는 10kHz다.")
                value = json.loads(input[-1].content)
                owner.mail_inputs.append(value)
                if owner.mail is not None:
                    return AIMessage(owner.mail)
                return AIMessage(
                    json.dumps(
                        {
                            "summary": SUMMARY,
                            "relations": [
                                {"id": ref["id"], "relation": "본문의 측정 결과를 뒷받침하는 자료다."}
                                for ref in value["files"]
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        return Model(messages=iter([]))


def pipeline(store: Store, fake: FakeModels) -> tuple[JobRunner, Path]:
    root = store.data_dir / "okf"
    with store.batch():
        pass  # Defaults no longer need database registration.
    gw = LlmGateway(MemoryCredentialStore(), fake)
    runner = JobRunner(
        store,
        {
            FILES: FilesJob(store.blobs, current_state, gw),
            MAILS: MailsJob(root, current_state, gw),
            OKF_RENDER: OkfRenderJob(
                root, current_state, okf_blob_text, interpretation_exists=interpretation_exists
            ),
        },
    )
    for kind in (OKF_RENDER, FILES, MAILS, OKF_RENDER):
        assert runner.run(runner.submit(kind)) == JobState.DONE
    return runner, root


@pytest.fixture
def relation_store(tmp_path: Path) -> Iterator[Store]:
    store = Store(tmp_path)
    try:
        yield store
    finally:
        store.close()


def _add_mail_with_quoted_image(store: Store, body: str) -> None:
    with store.batch() as c:
        c.execute("INSERT INTO mail(id,subject,created_at) VALUES (1,'측정 검토','2026-01-01')")
        c.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (1,'plain',?,2)",
            (body,),
        )
        c.executemany(
            "INSERT INTO body_block(mail_id,seq,kind,text_md) VALUES (1,?,?,?)",
            [(0, "new", body), (1, "quote", f"![이전 측정 화면](img:{QUOTED_HASH})")],
        )
        c.execute("INSERT INTO body_image VALUES (1,0,?,'cid')", (QUOTED_HASH,))
        c.execute("INSERT INTO image VALUES (?,'ok',800,600,0)", (QUOTED_HASH,))
        c.execute(
            "INSERT INTO image_text(blob_hash,status,description,created_at)"
            " VALUES (?,'done','이전 측정 화면','2026-01-01')",
            (QUOTED_HASH,),
        )


def _mail_runner(store: Store, fake: FakeModels, state: str = "indexed") -> JobRunner:
    gateway = LlmGateway(MemoryCredentialStore(), fake)
    job = MailsJob(store.data_dir / "okf", lambda _c, _mid: state, gateway)
    return JobRunner(store, {MAILS: job})


@pytest.mark.parametrize("state", ["indexed", "record_only"])
def test_quoted_only_image_gets_rule_relation_without_model_input(relation_store: Store, state: str) -> None:
    store = relation_store
    store.migrate(MIGRATIONS)
    body = "이번 측정 결과를 확인했습니다."
    _add_mail_with_quoted_image(store, body)
    fake = FakeModels()
    runner = _mail_runner(store, fake, state)
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == []
    c = store.writer
    assert tuple(c.execute("SELECT summary,summary_method FROM mail_interpretation").fetchone()) == (
        body,
        "body" if state == "indexed" else "record_only",
    )
    assert tuple(c.execute("SELECT blob_hash,relation,status,method FROM file_relation").fetchone()) == (
        QUOTED_HASH,
        QUOTED_RELATION,
        "done",
        "rule",
    )


def test_mail_with_quoted_image_and_attachment_asks_only_about_attachment(relation_store: Store) -> None:
    store = relation_store
    store.migrate(MIGRATIONS)
    _add_mail_with_quoted_image(store, "측정표를 첨부합니다.")
    with store.batch() as c:
        key = "b" * 64
        c.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
            " VALUES (1,1,'측정표.txt',?,'file')",
            (key,),
        )
        c.execute(
            "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
            " VALUES (?,'done','측정값 14V','text',1,'2026-01-01')",
            (key,),
        )
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,description,created_at)"
            " VALUES (?,'done','측정값 기록','2026-01-01')",
            (key,),
        )
    fake = FakeModels()
    runner = _mail_runner(store, fake)
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == [MAIL_STAGE]
    assert [ref["id"] for ref in fake.mail_inputs[0]["files"]] == ["att1"]
    assert [tuple(r) for r in c.execute("SELECT kind,relation,method FROM file_relation ORDER BY kind")] == [
        ("attachment", "본문의 측정 결과를 뒷받침하는 자료다.", "llm"),
        ("image", QUOTED_RELATION, "rule"),
    ]


def test_summary_still_made_by_model_and_unchanged_for_mail_without_new_body_files(
    relation_store: Store,
) -> None:
    store = relation_store
    store.migrate(MIGRATIONS)
    body = "새 장비의 전압을 다시 측정했습니다. 검토 기한은 2월 4일입니다. " * 4
    _add_mail_with_quoted_image(store, body)
    fake = FakeModels()
    runner = _mail_runner(store, fake)
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == [MAIL_STAGE]
    assert fake.mail_inputs == [{"title": "측정 검토", "body": body.strip(), "files": []}]
    c = store.writer
    assert tuple(c.execute("SELECT summary,summary_method FROM mail_interpretation").fetchone()) == (
        SUMMARY,
        "llm",
    )
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == [MAIL_STAGE]


def test_upgrade_does_not_reinterpret_existing_mails(relation_store: Store) -> None:
    store = relation_store
    store.migrate([m for m in MIGRATIONS if m.namespace != "interpretation" or m.version <= 4])
    body = "측정 결과를 확인했습니다."
    _add_mail_with_quoted_image(store, body)
    # T13 전 마이그레이션 4 저장소에서 이 합성 입력으로 계산한 값이다.
    previous_hash = "cba16232d7577afbc13134842c23b5025b6378fb3b5d750ada8152128ec32a53"
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
            " VALUES (1,'done',?,'body',?)",
            (body, previous_hash),
        )
        c.execute(
            "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status)"
            " VALUES (1,?,'image',0,'기존 모델 관계 문장','done')",
            (QUOTED_HASH,),
        )
    assert store.migrate(MIGRATIONS) == [
        ("interpretation", 5),
        ("interpretation", 6),
        ("interpretation", 7),
        ("interpretation", 8),
        ("interpretation", 9),
        ("interpretation", 10),
        ("interpretation", 11),
    ]
    value = mail_input(c, 1, "indexed")
    assert value is not None and value.input_hash == previous_hash
    fake = FakeModels()
    runner = _mail_runner(store, fake)
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == []
    assert tuple(
        c.execute("SELECT summary,summary_method,input_hash FROM mail_interpretation").fetchone()
    ) == (body, "body", previous_hash)
    assert tuple(c.execute("SELECT relation,method FROM file_relation").fetchone()) == (
        "기존 모델 관계 문장",
        "llm",
    )
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md='갱신된 측정 결과' WHERE mail_id=1")
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert fake.calls == []
    assert tuple(c.execute("SELECT relation,method FROM file_relation").fetchone()) == (
        QUOTED_RELATION,
        "rule",
    )


@pytest.mark.parametrize(
    ("state", "body", "method", "expected"),
    [
        ("indexed", "가" * 100, "body", "가" * 100),
        ("indexed", "가" * 101, "llm", ""),
        ("record_only", "짧은 기록", "record_only", "짧은 기록"),
        ("record_only", "단어 " * 50, "record_only", " ".join(["단어"] * 33) + "…"),
        ("record_only", "가" * 101, "record_only", "가" * 99 + "…"),
        # 규칙 요약은 description·목차 표 칸에도 쓰이므로 Markdown 기호 없는 한 줄 평문이다.
        ("record_only", "EV Weekly\nGlobal Edition", "record_only", "EV Weekly Global Edition"),
        (
            "record_only",
            "예약 등록\n\n| **항목** | **예약 정보** |\n|---|---|\n| 예약명 | [자료 협의](http://x.test) |",
            "record_only",
            "예약 등록 항목 예약 정보 예약명 자료 협의",
        ),
        ("indexed", "## 안내\n- **확인** 부탁드립니다", "body", "안내 확인 부탁드립니다"),
    ],
)
def test_summary_rules(state: str, body: str, method: str, expected: str) -> None:
    assert summary_rule(body, state) == (method, expected)
    assert len(expected) <= 100


@pytest.mark.parametrize(
    "value",
    [
        "{}",
        "[]",
        '{"summary":1,"relations":[]}',
        json.dumps({"summary": "s" * 151, "relations": []}),
        '{"summary":"s","relations":[{"id":"unknown","relation":"r"}]}',
        '{"summary":"s","relations":[{"id":"img1","relation":""}]}',
        '{"summary":"s","relations":[]}',
        '{"summary":"s","relations":[{"id":"img1","relation":"r"},{"id":"img1","relation":"r"}]}',
    ],
)
def test_invalid_mail_json(value: str) -> None:
    with pytest.raises(ValueError):
        parse_mail_reply(value, {"img1"})


def test_valid_mail_json() -> None:
    value = parse_mail_reply(
        '{"summary":"요약","relations":[{"id":"img1","relation":"참고 자료"}]}', {"img1"}
    )
    assert value.summary == "요약" and value.relations == {"img1": "참고 자료"}


@pytest.mark.parametrize(
    ("name", "mime", "ext"),
    [
        ("../evil.XLSX", "image/png", ".xlsx"),
        (r"C:\bad\a.jpeg", None, ".jpeg"),
        ("a.123456789", "image/png", ".png"),
        ("a.악성", None, ""),
        (None, "application/pdf", ".pdf"),
        ("plain", "unknown/format", ""),
        ("x.txt.exe", None, ".exe"),
        ("x.a-b", "image/png; charset=x", ".png"),
    ],
)
def test_extensions(name: str | None, mime: str | None, ext: str) -> None:
    assert extension(name, mime) == ext


def test_sanitization_and_heading_demotion() -> None:
    value = clean(
        "# 제목\n<b>글자</b> [외부](https://example.com) ![그림](file:///secret)\n"
        "[r][ref]\n[ref]: https://example.com\n<https://example.com>\n"
        "<!-- injected -->\nhttps://example.com",
        4,
    )
    assert "##### 제목" in value and "글자 외부 그림" in value
    assert not any(v in value for v in ("https:", "file:", "<b>", "<!--"))
    assert clean("# 제목", 3) == "#### 제목"


def _bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.slow
def test_sample_pipeline_layers_links_relations_and_determinism(extracted_store: Store) -> None:
    fake = FakeModels()
    runner, root = pipeline(extracted_store, fake)
    conn = extracted_store.writer
    mails = list(root.glob("mails/*/m-*.md"))
    originals = [p for p in mails if re.fullmatch(r"m-\d+", p.stem)]
    assert len(originals) >= 201
    assert len(list(root.glob("ai/mails/*/m-*.md"))) >= 201
    for p in originals:
        text = p.read_text("utf-8")
        assert "layer: normalized" in text and f"format_version: {FORMAT_VERSION}" in text
        assert not any(v in text for v in (SUMMARY, DESCRIPTION, "모델 그림 설명", "自动生成"))
        mid = int(p.stem[2:])
        source = "\n\n".join(
            r[0]
            for r in conn.execute(
                "SELECT text_md FROM body_block WHERE mail_id = ? AND kind = 'new' ORDER BY seq", (mid,)
            )
        )
        expected_hashes = re.findall(r"!\[[^\]]*\]\(img:([a-f0-9]{64})\)", source)
        actual_hashes = re.findall(r"!\[[^\]]*\]\(../../files/[a-f0-9]{2}/([a-f0-9]{64})[^)]*\)", text)
        assert actual_hashes[: len(expected_hashes)] == expected_hashes
        for n, a in enumerate(
            conn.execute(
                "SELECT * FROM attachment a WHERE mail_id = ? AND is_inline = 0 AND NOT EXISTS"
                " (SELECT 1 FROM body_image b WHERE b.mail_id = a.mail_id AND b.blob_hash = a.blob_hash"
                " AND a.content_id IS NOT NULL) ORDER BY ordinal",
                (mid,),
            ),
            1,
        ):
            t = conn.execute(
                "SELECT * FROM attachment_text WHERE blob_hash = ?", (a["blob_hash"],)
            ).fetchone()
            if t and t["status"] == "done" and t["text_md"]:
                doc = p.with_name(f"{p.stem}.a{n}.md")
                assert doc.exists() and doc.name in text
                assert "type: AttachmentText\nlayer: normalized" in doc.read_text("utf-8")
        ai = root / f"ai/mails/{p.parent.name}/{p.name}"
        if ai.exists():
            value = ai.read_text("utf-8")
            assert "type: MailInterpretation\nlayer: ai" in value
            assert f'interpretation: "../../ai/mails/{p.parent.name}/{p.name}"' in text
            refs = mail_files(conn, mid, source)
            assert value.count("- 본문과의 관계:") == len(refs)
            assert "(해석 실패)" not in value
    # 장식은 AI 표에 들어가지 않는다. 동일 내용 이미지의 비전은 한 번이다(스캔은 쪽마다).
    assert (
        conn.execute(
            "SELECT count(*) FROM image_text t JOIN image i ON i.blob_hash=t.blob_hash"
            " WHERE i.is_decorative = 1"
        ).fetchone()[0]
        == 0
    )
    from pypdfium2 import PdfDocument  # type: ignore[import-untyped]

    n_images = conn.execute("SELECT count(*) FROM image WHERE status='ok' AND is_decorative=0").fetchone()[0]
    pages = 0
    for scan in conn.execute("SELECT blob_hash FROM attachment_text WHERE status='no_text_layer'"):
        pdf = PdfDocument(extracted_store.blobs.read(scan[0]))
        pages += min(10, len(pdf))
        pdf.close()
    assert n_images >= 26
    assert fake.calls.count(VISION_STAGE) == n_images + pages
    # 첨부 설명은 기록 전용 메일 것도 만든다. 메일 Markdown은 등재 메일만 있어(2026-12-05) 상태로 고른다.
    interpreted = conn.execute(
        "SELECT s.mail_id FROM mail_status s JOIN mail m ON m.id=s.mail_id"
        " WHERE s.state IN ('indexed','record_only') AND m.is_restored=0"
    ).fetchall()
    attachments = {
        ref.blob_hash
        for (mid,) in interpreted
        for ref in mail_files(conn, int(mid), "")
        if ref.kind == "attachment"
    }
    assert fake.calls.count(DESCRIPTION_STAGE) == len(attachments)
    assert (
        conn.execute("SELECT count(*) FROM mail_interpretation WHERE length(summary)>100").fetchone()[0] == 0
    )
    assert (
        conn.execute("SELECT count(*) FROM file_relation WHERE relation='' OR status!='done'").fetchone()[0]
        == 0
    )
    for p in root.rglob("*.md"):
        for link in re.findall(r"\]\(([^)]+)\)", p.read_text("utf-8")):
            assert (p.parent / link).resolve().is_file(), (p, link)
            assert (p.parent / link).resolve().is_relative_to(root.resolve())
    before, calls = _bytes(root), len(fake.calls)
    for kind in (FILES, MAILS, OKF_RENDER):
        assert runner.run(runner.submit(kind)) == JobState.DONE
    OkfWriter(conn, root, current_state, okf_blob_text, interpretation_exists).render(
        [int(p.stem[2:]) for p in originals]
    )
    assert _bytes(root) == before and len(fake.calls) == calls
    # AI층만 비우면 정규화 문서의 interpretation 링크만 바뀐다.
    for table in ("file_relation", "mail_interpretation", "image_text", "attachment_interpretation"):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608 - 시험의 상수 표 목록
    OkfWriter(conn, root, current_state, okf_blob_text, interpretation_exists).render(
        [int(p.stem[2:]) for p in originals]
    )
    after = _bytes(root)
    for path in before:
        if path.startswith("mails/"):
            assert re.sub(rb"(?m)^interpretation:.*$", b"", after[path]) == re.sub(
                rb"(?m)^interpretation:.*$", b"", before[path]
            ), path


@pytest.mark.slow
def test_failed_vision_stays_failed_and_retryable(extracted_store: Store) -> None:
    fake = FakeModels(vision="no image")
    with extracted_store.batch():
        pass  # Defaults no longer need database registration.
    gw = LlmGateway(MemoryCredentialStore(), fake)
    job = FilesJob(extracted_store.blobs, current_state, gw)
    runner = JobRunner(extracted_store, {FILES: job})
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    conn = extracted_store.writer
    hashes = [r[0] for r in conn.execute("SELECT blob_hash FROM image_text WHERE status='refused'")]
    assert hashes
    assert conn.execute("SELECT count(*) FROM image_text WHERE attempts!=3").fetchone()[0] == 0
    before = len(fake.calls)
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    assert len(fake.calls) == before
    assert retry(conn, hashes) >= len(hashes)
    assert job.pending(conn, 100)


@pytest.mark.slow
def test_failed_mail_is_not_selected_again(extracted_store: Store) -> None:
    fake = FakeModels(mail='{"summary":"' + "x" * 151 + '","relations":[]}')
    runner, _ = pipeline(extracted_store, fake)
    conn = extracted_store.writer
    failed = [r[0] for r in conn.execute("SELECT mail_id FROM mail_interpretation WHERE status='failed'")]
    assert failed
    before = len(fake.calls)
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert len(fake.calls) == before
    assert retry(conn, mail_ids=failed) == len(failed)


@pytest.mark.slow
def test_excluded_mail_not_processed(extracted_store: Store) -> None:
    fake = FakeModels()
    with extracted_store.batch():
        pass  # Defaults no longer need database registration.
    gw = LlmGateway(MemoryCredentialStore(), fake)
    job = FilesJob(extracted_store.blobs, lambda c, m: "excluded", gw)
    assert not job.pending(extracted_store.writer, 100)
    runner = JobRunner(
        extracted_store, {MAILS: MailsJob(extracted_store.data_dir / "okf", lambda c, m: "excluded", gw)}
    )
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert not fake.calls


@pytest.mark.slow
def test_signature_and_input_change(extracted_store: Store) -> None:
    runner, root = pipeline(extracted_store, FakeModels())
    conn = extracted_store.writer
    # 짧은 회신도 회신 대상이 있으면 모델 요약이므로, 회신 대상이 없는 메일을 골라 본문을 줄인다.
    candidates = (
        (row[0], mail_input(conn, row[0], "indexed"))
        for row in conn.execute("SELECT mail_id FROM mail_interpretation ORDER BY mail_id")
    )
    mid, value = next((m, v) for m, v in candidates if v is not None and v.reply is None)
    conn.execute(
        "UPDATE mail_body SET new_body_md=?, signature_md=? WHERE mail_id=?",
        ("짧은 본문\n\n홍길동 드림", "홍길동 드림", mid),
    )
    new = mail_input(conn, mid, "indexed")
    assert new is not None and new.body == "짧은 본문" and new.input_hash != value.input_hash
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert (
        conn.execute("SELECT summary FROM mail_interpretation WHERE mail_id=?", (mid,)).fetchone()[0]
        == "짧은 본문"
    )
    original = next(root.glob(f"mails/*/m-{mid:06d}.md"))
    interpreted = root / f"ai/mails/{original.parent.name}/{original.name}"
    with extracted_store.batch() as c:
        set_override(c, mid, "excluded")
    for kind in (MAILS, OKF_RENDER):
        assert runner.run(runner.submit(kind)) == JobState.DONE
    assert not original.exists() and not interpreted.exists()
    with extracted_store.batch() as c:
        set_override(c, mid, "indexed")
    for kind in (MAILS, OKF_RENDER):
        assert runner.run(runner.submit(kind)) == JobState.DONE
    assert original.exists() and interpreted.exists()
