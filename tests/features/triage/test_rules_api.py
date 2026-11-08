from __future__ import annotations

import json
import os
import shutil
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.store import Store
from mailmgr.features.ingestion.domain.headers import auto_markers
from mailmgr.features.triage.adapters.toast import show_toast, toast_xml
from mailmgr.features.triage.domain.rules import (
    LlmVerdict,
    is_noreply,
    is_sent_folder,
    llm_decision,
    match_sender_rule,
    parse_llm_reply,
    rule_decision,
)

from .test_triage import NEWSLETTER, FakeLlm, _triage


def test_noreply_sent_folder_and_sender_rules() -> None:
    assert is_noreply("approval-noreply@x.example") and is_noreply("no-reply@x.example")
    assert is_noreply("MAILER-DAEMON@x.example") and not is_noreply("noh.kim@x.example")
    assert is_sent_folder("\\\\test_mailbox\\보낸 편지함") and is_sent_folder("Sent Items")
    assert not is_sent_folder("받은 편지함")
    rules = {"a@x.example": "indexed", "@x.example": "excluded"}
    assert match_sender_rule(rules, "A@X.example") == ("a@x.example", "indexed")
    assert match_sender_rule(rules, "b@x.example") == ("@x.example", "excluded")
    assert match_sender_rule(rules, "b@y.example") is None


def test_rule_order() -> None:
    base = {"sender_rule": None, "from_owner": False, "markers": [], "noreply": False, "conversation": False}
    assert rule_decision(**base) is None  # type: ignore[arg-type]
    d = rule_decision(**{**base, "sender_rule": ("@x", "excluded"), "from_owner": True})  # type: ignore[arg-type]
    assert d is not None and (d.state, d.rule_id) == ("excluded", "sender_rule:@x")
    d = rule_decision(**{**base, "from_owner": True, "noreply": True})  # type: ignore[arg-type]
    assert d is not None and d.rule_id == "owner"
    d = rule_decision(**{**base, "markers": ["list-id"], "conversation": True})  # type: ignore[arg-type]
    assert d is not None and (d.state, d.rule_id) == ("record_only", "auto_marker")
    d = rule_decision(**{**base, "conversation": True})  # type: ignore[arg-type]
    assert d is not None and (d.state, d.decided_by) == ("indexed", "thread_inherit")


def test_llm_reply_parsing_and_asking() -> None:
    v = parse_llm_reply('생각: ...\n{"state": "record_only", "confidence": 1.4, "reason": "알림"}')
    assert v == LlmVerdict("record_only", 1.0, "알림")
    for bad in ("없음", '{"state": "spam"}', '{"state": "indexed", "confidence": "높음"}'):
        with pytest.raises(ValueError):
            parse_llm_reply(bad)
    ex = llm_decision(LlmVerdict("excluded", 0.99, "광고"))
    assert (ex.state, ex.decided_by, ex.ask) == ("excluded", "llm", None)  # 제외도 바로 적용한다
    unsure = llm_decision(LlmVerdict("record_only", 0.3, "모름"))
    assert (unsure.state, unsure.ask) == ("indexed", "llm_unsure")
    unsure_ex = llm_decision(LlmVerdict("excluded", 0.3, "광고일지도"))
    assert (unsure_ex.state, unsure_ex.ask) == ("record_only", "llm_unsure")
    ok = llm_decision(LlmVerdict("record_only", 0.9, "공지"))
    assert (ok.state, ok.decided_by, ok.ask) == ("record_only", "llm", None)


def test_auto_markers_from_transport_headers() -> None:
    headers = (
        "Received: from x\r\nAuto-Submitted: auto-generated\r\nPrecedence: bulk\r\n"
        "List-Unsubscribe:\r\n <mailto:u@x.example>\r\nSubject: hi\r\n"
    )
    assert auto_markers(headers) == ["auto-submitted:auto-generated", "list-unsubscribe", "precedence:bulk"]
    assert auto_markers("Auto-Submitted: no\r\nPrecedence: first-class\r\n") == []
    assert auto_markers(None) == []


def test_toast_escapes_text_and_uses_powershell() -> None:
    xml = toast_xml("판단함 <3>", "a & b", "http://127.0.0.1:8765/#decisions")
    assert "&lt;3&gt;" in xml and "a &amp; b" in xml and 'launch="http://127.0.0.1:8765/#decisions"' in xml
    seen: list[list[str]] = []
    assert show_toast("t", "b", "http://127.0.0.1:8765/", run=lambda cmd: seen.append(cmd) or 0)
    assert seen[0][0] == "powershell.exe" and "-EncodedCommand" in seen[0]


def test_decision_and_exclusion_api(sample_store: Store, tmp_path: Path) -> None:
    _triage(sample_store, FakeLlm({NEWSLETTER: ("excluded", 0.3)}))
    data = sample_store.data_dir
    sample_store.close()
    app = create_app(Settings(port=8765, data_dir=data, web_dist=tmp_path / "no-web"))
    origin = {"Origin": "http://127.0.0.1:8765"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        got = client.get("/api/decisions").json()
        assert got["recent_excluded"] == 0
        assert len(got["items"]) == 1 and got["waiting"] == 0
        item = got["items"][0]
        assert item["default_state"] == "record_only" and item["mail_count"] >= 1
        r = client.post(f"/api/decisions/{item['id']}/answer", json={"choice": "excluded"}, headers=origin)
        assert r.status_code == 200
        assert (
            client.post(
                f"/api/decisions/{item['id']}/answer", json={"choice": "excluded"}, headers=origin
            ).status_code
            == 404
        )
        excluded = client.get("/api/excluded").json()["items"]
        assert len(excluded) == item["mail_count"]
        assert all(x["source"] == "decision" and not x["recent"] for x in excluded)
        mail_id = excluded[0]["id"]
        assert (
            client.post(f"/api/mails/{mail_id}/triage", json={"state": "indexed"}, headers=origin).status_code
            == 200
        )
        assert len(client.get("/api/excluded").json()["items"]) == item["mail_count"] - 1
        assert (
            client.post(f"/api/mails/{mail_id}/triage", json={"state": "spam"}, headers=origin).status_code
            == 422
        )
        # 다른 사이트에서 온 쓰기 요청은 막는다
        bad = {"Origin": "http://evil.example.com"}
        assert (
            client.post(f"/api/mails/{mail_id}/triage", json={"state": "excluded"}, headers=bad).status_code
            == 403
        )


def _local_model() -> str | None:
    if os.environ.get("MAILMGR_TEST_LLM") != "1":
        return None
    model = os.environ.get("MAILMGR_TEST_TRIAGE_MODEL", "gemma4:e4b")
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1) as resp:
            names = {m["name"] for m in json.load(resp)["models"]}
    except OSError:
        return None
    return model if model in names else None


@pytest.mark.skipif(
    _local_model() is None, reason="로컬 LLM 시험은 MAILMGR_TEST_LLM=1이고 Ollama 모델이 있을 때만"
)
def test_local_llm_triage_matches_ground_truth(normalized_dir: Path, tmp_path: Path) -> None:
    """로컬 모델(기본 gemma4:e4b)로 샘플을 판정해 정답 noise 표시와 맞춘다."""
    from mailmgr.app.assembly import ensure_default_llm, gateway
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.core.llm import StageConfig, load_stage, save_stage
    from mailmgr.features.triage.service import TRIAGE, TriageJob, gateway_classifier

    from ..ingestion.conftest import GROUND_TRUTH

    shutil.copytree(normalized_dir, tmp_path / "data")
    store = Store(tmp_path / "data")
    with store.batch() as conn:
        ensure_default_llm(conn)
        st = load_stage(conn, "triage")
        save_stage(
            conn,
            StageConfig(
                st.stage,
                st.endpoint,
                str(_local_model()),
                st.effort,
                st.system_prompt,
                st.prompt_version,
                st.max_tokens,
            ),
        )
    settings = Settings(data_dir=tmp_path / "data")
    runner = JobRunner(store, {TRIAGE: TriageJob(gateway_classifier(gateway(settings)))})
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE
    q = store.writer.execute
    assert q("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    gt = {
        m["internet_message_id"].lower(): m for m in json.loads(GROUND_TRUTH.read_text("utf-8"))["messages"]
    }
    rows = q(
        "SELECT m.internet_message_id, s.state, s.source FROM mail m JOIN mail_status s ON s.mail_id = m.id"
        " WHERE m.is_restored = 0"
    ).fetchall()
    # 업무 메일(정답 noise 아님)은 절대 자동 제외하지 않는다
    assert not [r for r in rows if r["state"] == "excluded" and not gt[r[0].lower()]["noise"]]
    llm_rows = [r for r in rows if r["source"] in ("llm", "default")]
    hits = sum(
        1
        for r in llm_rows
        if (r["state"] != "indexed") == bool(gt[r[0].lower()]["noise"])  # noise는 기록 전용·제외 모두 정답
    )
    print(f"\nLLM 판정 {len(llm_rows)}통 중 정답 {hits}통, 전체 메일 {len(rows)}통")
    for r in llm_rows:
        m = gt[r[0].lower()]
        if (r["state"] != "indexed") != bool(m["noise"]):
            print("  다름:", m["id"], m["subject"], "→", r["state"])
    # 위험한 쪽(업무 메일을 기록 전용으로 내려 요약에서 빠짐)은 거의 없어야 하고, 반대쪽은 조금 허용한다
    demoted = [r for r in llm_rows if not gt[r[0].lower()]["noise"] and r["state"] != "indexed"]
    assert len(demoted) <= 1, demoted
    assert hits >= 0.65 * len(llm_rows)  # 모델 출력이 실행마다 조금 달라 여유를 둔다
    noise = [r for r in rows if gt[r[0].lower()]["noise"]]
    assert sum(r["state"] != "indexed" for r in noise) >= 0.75 * len(noise)
    store.close()
