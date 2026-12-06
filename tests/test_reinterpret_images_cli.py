import base64
from dataclasses import replace
from io import BytesIO
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel, ParrotFakeChatModel
from PIL import Image

from features.search.conftest import FakeEmbedding, add_mail, indexer, run_index
from mailmgr.app import cli
from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.core.jobs import GpuLease, RunLock
from mailmgr.core.llm import (
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.features.interpretation.okf import InterpretationWriter
from mailmgr.features.search.service import chunk_text
from mailmgr.features.triage.service import current_state


@pytest.fixture
def mail_data(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    store = open_store(settings.data_dir, settings.config_dir)
    yield settings, store
    store.close()


def _add_image(store, conn, mid, *, decorative=False):
    buffer = BytesIO()
    Image.new("RGB", (40, 40), color=(mid, 10, 20)).save(buffer, format="PNG")
    digest = store.blobs.put(buffer.getvalue())
    add_mail(conn, mid, body="합성 본문")
    conn.execute("INSERT INTO body_image VALUES(?,0,?,'cid')", (mid, digest))
    conn.execute("INSERT INTO image VALUES(?,'ok',40,40,?)", (digest, decorative))
    conn.execute(
        "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
        " VALUES(?,'done','이전글자','이전설명','2026-11-01')",
        (digest,),
    )
    conn.execute(
        "INSERT INTO image_summary(blob_hash,status,summary,created_at)"
        " VALUES(?,'done','이전요약','2026-11-01')",
        (digest,),
    )
    conn.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES(?,'done','합성 요약','body','old')",
        (mid,),
    )
    return digest


def test_reinterpret_images_updates_only_successful_images_and_their_dependents(mail_data, monkeypatch):
    from mailmgr.app import image_repair_cli

    settings, store = mail_data
    with store.batch() as conn:
        good = _add_image(store, conn, 1)
        bad = _add_image(store, conn, 2)
        decorative = _add_image(store, conn, 3, decorative=True)
        signature = _add_image(store, conn, 5)
        conn.execute("INSERT INTO signature_image VALUES(5,?)", (signature,))
        add_mail(conn, 4)
        conn.execute("INSERT INTO body_image VALUES(4,0,?,'cid')", (good,))
        conn.execute(
            "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
            " VALUES(4,'done','합성 요약','body','old')"
        )
    documents = InterpretationWriter(store.writer, settings.data_dir / "okf", current_state)
    for mid in (1, 2, 3, 4):
        documents.render(mid)
    failed_doc = settings.data_dir / "okf" / documents.relative(2)
    failed_before = failed_doc.read_bytes()
    embedding = FakeEmbedding()
    run_index(indexer(store, embedding)[0])
    embedding.calls.clear()

    config = store.config
    stage = load_stage(config, "image_text")
    save_stage(config, replace(stage, retries=0))
    calls = []

    def chat(endpoint, stage, _key):
        def reply(messages):
            calls.append((endpoint.name, stage.stage))
            if stage.stage == "image_summary":
                assert "새글자" in messages[-1].text
                return "새이미지요약"
            assert stage.stage == "image_text" and stage.max_tokens == 2048
            assert all(word in stage.system_prompt for word in ("눈금", "범례", "계열", "색", "Markdown"))
            url = messages[-1].content[1]["image_url"]["url"]
            with Image.open(BytesIO(base64.b64decode(url.split(",")[1]))) as image:
                marker = image.getpixel((0, 0))[0]
            return "새글자\n설명: 새설명" if marker == 1 else "형식 오류"

        class Model(ParrotFakeChatModel):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                return GenericFakeChatModel(messages=iter([reply(messages)]))._generate(messages)

        return Model()

    def gateway(_settings):
        return LlmGateway(MemoryCredentialStore(), chat, config=config)

    runtime = SimpleNamespace(
        index_embedding=embedding,
        lease=GpuLease({"embedding": embedding.unload, "ollama": lambda: None}),
        bind_tokenizer=lambda: None,
        configure=lambda conn: None,
        close=lambda: None,
    )
    monkeypatch.setattr(image_repair_cli, "gateway", gateway)
    monkeypatch.setattr(image_repair_cli, "SearchRuntime", lambda _settings: runtime)
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "repair",
                "reinterpret-images",
                "--data-dir",
                str(settings.data_dir),
                "--config-dir",
                str(settings.config_dir),
            ]
        )
    assert exc.value.code == 1  # 일부 실패를 종료 코드로 알린다.
    assert calls == [("ollama", "image_text"), ("ollama", "image_text"), ("ollama", "image_summary")]
    readings = {
        r["blob_hash"]: (r["text_md"], r["description"], r["summary"])
        for r in store.writer.execute("SELECT * FROM image_text JOIN image_summary USING(blob_hash)")
    }
    assert readings[good] == ("새글자", "새설명", "새이미지요약")
    assert readings[bad] == readings[decorative] == ("이전글자", "이전설명", "이전요약")
    assert failed_doc.read_bytes() == failed_before
    for mid in (1, 4):
        assert "새글자" in (settings.data_dir / "okf" / documents.relative(mid)).read_text(encoding="utf-8")
    indexed = [
        chunk_text(store.writer, r[0], count_tokens=embedding.count_tokens)
        for r in store.writer.execute("SELECT id FROM index_chunk WHERE owner_key=?", (good,))
    ]
    assert any("새글자" in text and "새이미지요약" in text for text in indexed)
    job = store.writer.execute("SELECT params FROM job WHERE kind='search.index' ORDER BY id DESC").fetchone()
    assert job is not None and '"mail_ids": [1, 4]' in job[0]


@pytest.mark.parametrize(
    ("selection", "expected_endpoints"),
    [
        ("synthetic-one:2,synthetic-*", ("synthetic-one", "synthetic-one", "synthetic-two")),
        ("nvidia:9", ("nvidia",) * 9),
    ],
)
def test_reinterpret_images_runs_all_expanded_slots_concurrently(mail_data, selection, expected_endpoints):
    from mailmgr.app.image_repair_cli import selected_endpoints
    from mailmgr.features.interpretation.repair import reinterpret_images

    _, store = mail_data
    with store.batch() as conn:
        for mid in range(1, len(expected_endpoints) + 1):
            _add_image(store, conn, mid)
    for name, url in (
        ("synthetic-one", "http://synthetic-one.invalid"),
        ("synthetic-two", "http://synthetic-two.invalid"),
        ("nvidia", "http://127.0.0.1:8767/v1"),
    ):
        endpoint = Endpoint(name, EndpointKind.OPENAI, url)
        save_endpoint(store.config, endpoint)
    endpoints = selected_endpoints(selection, store.config)
    assert endpoints == expected_endpoints
    barrier = Barrier(len(expected_endpoints))
    lock = Lock()
    seen = []

    def chat(endpoint, stage, _key):
        with lock:
            seen.append((endpoint.name, stage.stage))
        barrier.wait(timeout=5)
        return GenericFakeChatModel(messages=iter(["동시해석\n설명: 합성 이미지"]))

    gateway = LlmGateway(MemoryCredentialStore(), chat, config=store.config)
    updates = reinterpret_images(store, gateway, endpoints)
    assert len(updates.hashes) == len(expected_endpoints) and updates.failed == 0
    assert sorted(seen) == [(name, "image_text") for name in endpoints]
    assert load_stage(store.config, "image_text").endpoint == "ollama"


def test_reinterpret_images_rejects_a_running_process(mail_data, monkeypatch, capsys):
    from mailmgr.app import image_repair_cli

    settings, _ = mail_data
    monkeypatch.setattr(image_repair_cli, "open_store", lambda *_: pytest.fail("잠금보다 먼저 DB 열기"))
    with RunLock(settings.data_dir), pytest.raises(SystemExit) as exc:
        cli.main(["repair", "reinterpret-images", "--data-dir", str(settings.data_dir)])
    assert exc.value.code == 1 and "실행 중" in capsys.readouterr().err
