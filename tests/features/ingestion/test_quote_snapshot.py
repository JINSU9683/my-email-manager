"""인용 파서 기준선: 저장된 원본을 지금 파서로 읽은 조각 요약과 두 요약의 차이(일반화 계획 0단계)."""

from __future__ import annotations

import json
from pathlib import Path

from mailmgr.app.cli import main
from mailmgr.features.ingestion.normalize import Normalizer
from mailmgr.features.ingestion.quote_snapshot import diff_snapshots, snapshot_mail, snapshot_mails

from ..viewer.test_viewer import env as env
from .synth import mail, put

QUOTED = (
    '<p>답장입니다.</p><div id="divRplyFwdMsg">보낸 사람: 가상인 &lt;sender@example.test&gt;<br>'
    "보낸 날짜: 2026-11-09 15:38<br>받는 사람: reader@example.test<br>제목: 견적</div><p>예전 본문</p>"
)
NO_SENT = (
    '<p>답장</p><div id="divRplyFwdMsg">보낸 사람: 가상인<br>제목: 견적<br>받는 사람: r@example.test</div>'
)


def _put(env: tuple, key: str, html: str) -> int:
    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(key, subject="RE: 견적", sender=("나", "me@example.test"), to=[], minutes=len(key), html=html),
    )
    store.writer.commit()
    return mid


def test_snapshot_records_segments_without_text_by_default(env: tuple) -> None:
    store = env[0]
    mid = _put(env, "quoted", QUOTED)
    row = snapshot_mail(Normalizer(store.writer, store.blobs), mid)
    assert row["mail_id"] == mid
    assert row["key"] == "<quoted@example.test>"
    assert [s["kind"] for s in row["segments"]] == ["new", "quote"]
    quote = row["segments"][1]
    header = quote["header"]
    assert header["sent"] == "2026-11-09T15:38:00"
    assert header["missing"] == []
    assert header["to"] == 1
    # 글·이름·주소·제목은 기본으로 남기지 않는다(회사 PC 요약을 넘겨도 메일 글이 없다).
    dumped = json.dumps(row, ensure_ascii=False)
    for secret in ("예전 본문", "가상인", "sender@example.test", "견적", "답장입니다"):
        assert secret not in dumped
    assert len(quote["hash"]) == 12 and quote["chars"] == len("예전 본문")


def test_snapshot_with_text_keeps_values_for_review(env: tuple) -> None:
    store = env[0]
    mid = _put(env, "quoted", QUOTED)
    row = snapshot_mail(Normalizer(store.writer, store.blobs), mid, with_text=True)
    quote = row["segments"][1]
    assert quote["text"] == "예전 본문"
    assert quote["header"]["sender_address"] == "sender@example.test"
    assert quote["header"]["subject"] == "견적"
    assert "보낸 사람: 가상인" in quote["header"]["raw"]


def test_snapshot_keeps_going_after_unreadable_mail(env: tuple) -> None:
    store = env[0]
    good = _put(env, "good", QUOTED)
    bad = _put(env, "bad", QUOTED)
    store.writer.execute("UPDATE mail SET canonical_raw_id=NULL WHERE id=?", (bad,))
    store.writer.commit()
    rows = list(snapshot_mails(store.writer, store.blobs))
    by_id = {row["mail_id"]: row for row in rows}
    assert by_id[good]["error"] is None
    assert by_id[bad]["error"] and by_id[bad]["segments"] == []


def _row(key: str, *quotes: dict, error: str | None = None) -> dict:
    segments = [{"kind": "new", "hash": "n" * 12, "chars": 3}]
    for q in quotes:
        header = {k: v for k, v in q.items() if k != "hash"}  # "hash"는 조각 글의 해시로 쓴다
        segments.append({"kind": "quote", "hash": q.get("hash", "q" * 12), "chars": 5, "header": header})
    return {"mail_id": 1, "key": key, "error": error, "segments": segments}


def _header(missing: list[str], sent: str | None = "2026-11-09T15:38:00", **extra: object) -> dict:
    return {"missing": missing, "sent": sent, "to": 1, "sender": "s" * 12, **extra}


def test_diff_classifies_gains_losses_and_splits() -> None:
    base = [
        _row("<a>", _header(["sent"], sent=None)),  # 보낸 시각을 얻음
        _row("<b>", _header([])),  # 보낸 사람을 잃음
        _row("<c>", _header([])),  # 인용이 둘로 갈림
        _row("<d>", _header([])),  # 그대로
        _row("<e>", _header([])),  # 본문만 바뀜
        _row("<gone>", _header([])),
    ]
    new = [
        _row("<a>", _header([])),
        _row("<b>", _header(["sender"], sender=None)),
        _row("<c>", _header([]), _header(["sender", "sent", "to"], sent=None)),
        _row("<d>", _header([])),
        _row("<e>", _header([], hash="x" * 12)),
        _row("<added>", _header([])),
    ]
    result = diff_snapshots(base, new)
    assert result["mails"] == {"base": 6, "new": 6, "common": 5, "only_base": 1, "only_new": 1}
    assert result["changed"]["fixed"] == ["<a>"]
    assert result["changed"]["broken"] == ["<b>"]
    assert result["changed"]["quote_count"] == ["<c>"]
    assert result["changed"]["text_only"] == ["<e>"]
    assert result["unchanged"] == 1
    # 머리 항목이 빠진 인용 수(파싱 실패와 같은 기준: 보낸 사람 또는 보낸 시각 없음)
    assert result["failures"]["base"] == {"total": 1, "sender": 0, "sent": 1, "to": 0}
    assert result["failures"]["new"] == {"total": 2, "sender": 2, "sent": 1, "to": 1}


def test_diff_counts_read_errors() -> None:
    result = diff_snapshots([_row("<a>", error="원본 없음")], [_row("<a>", _header([]))])
    assert result["changed"]["error_fixed"] == ["<a>"]


def test_cli_writes_snapshot_and_diff(env: tuple, tmp_path: Path, capsys: object) -> None:
    store = env[0]
    _put(env, "quoted", QUOTED)
    _put(env, "nosent", NO_SENT)
    store.close()
    data = Path(store.data_dir)
    base = tmp_path / "base.jsonl"
    main(["debug", "quote-snapshot", "--data-dir", str(data), "--out", str(base)])
    lines = base.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    report = tmp_path / "diff.json"
    main(["debug", "quote-diff", str(base), str(base), "--json", str(report)])
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "그대로 2" in out
    assert json.loads(report.read_text(encoding="utf-8"))["unchanged"] == 2


def test_snapshot_counts_signed_tail_headerless_quote_as_absent_in_source(env: tuple) -> None:
    from .synth import SIGNED_TAIL_HTML, SIGNED_TAIL_SENDER

    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail("tail", subject="RE: 출하", sender=SIGNED_TAIL_SENDER, to=[], minutes=3, html=SIGNED_TAIL_HTML),
    )
    store.writer.commit()
    row = snapshot_mail(Normalizer(store.writer, store.blobs), mid)
    quotes = [seg for seg in row["segments"] if seg["kind"] == "quote"]
    assert len(quotes) == 1
    assert quotes[0]["header"]["absent"] == ["sender", "sent", "to"]
