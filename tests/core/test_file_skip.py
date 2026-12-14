from __future__ import annotations

from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import Attachments
from mailmgr.core.file_skip import SKIP_SETTING, SkipRule, skip_rule
from mailmgr.core.store import Store, now_utc


def _seed_mail(store: Store, mail_id: int, state: str = "indexed") -> None:
    now = now_utc()
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail (id, subject, received_at, is_restored, created_at) VALUES (?, ?, ?, 0, ?)",
            (mail_id, f"메일 {mail_id}", now, now),
        )
        conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, decided_at) VALUES (?, ?, 'rule', ?)",
            (mail_id, state, now),
        )


def _add_attachment(store: Store, mail_id: int, ordinal: int, filename: str | None, blob_hash: str) -> None:
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO attachment (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
            " VALUES (?, ?, ?, 'application/octet-stream', 10, ?, 'file', 0)",
            (mail_id, ordinal, filename, blob_hash),
        )


def test_name_skipped_cases() -> None:
    assert SkipRule(frozenset({"xlsx"})).name_skipped("A.XLSX") is True
    assert SkipRule(frozenset({"gz"})).name_skipped("자료.tar.gz") is True
    assert SkipRule(frozenset({"tar.gz"})).name_skipped("자료.tar.gz") is True
    assert SkipRule(frozenset({"xlsx"})).name_skipped("폴더/부록/A.XLSX") is True
    assert SkipRule(frozenset({"xlsx"})).name_skipped(None) is False
    assert SkipRule(frozenset({"xlsx"})).name_skipped("README") is False
    assert SkipRule(frozenset({"gitignore"})).name_skipped(".gitignore") is False
    assert SkipRule(frozenset()).name_skipped("a.xlsx") is False


def test_hash_skipped_only_when_every_name_skipped(tmp_path: Path) -> None:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    try:
        _seed_mail(store, 1, "indexed")
        _seed_mail(store, 2, "record_only")
        _seed_mail(store, 3, "excluded")

        # 같은 해시 h_both: 메일 1엔 a.xlsx, 메일 2엔 a.bin
        _add_attachment(store, 1, 0, "a.xlsx", "h_both")
        _add_attachment(store, 2, 0, "a.bin", "h_both")

        # h_xlsx_only: 대상 메일엔 report.xlsx, 제외 메일에만 report.bin
        _add_attachment(store, 1, 1, "report.xlsx", "h_xlsx_only")
        _add_attachment(store, 3, 0, "report.bin", "h_xlsx_only")

        # h_noname: 이름 없는 첨부
        _add_attachment(store, 1, 2, None, "h_noname")

        # h_body: 본문 이미지이면서 첨부 이름도 png인 경우 — 본문 이미지는 거르지 않는다
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, normalizer_version)"
                " VALUES (1, 'plain', '', 1)"
            )
            conn.execute(
                "INSERT INTO body_image (mail_id, seq, blob_hash, origin) VALUES (1, 0, 'h_body', 'cid')"
            )
        _add_attachment(store, 1, 3, "inline.png", "h_body")

        only_xlsx = SkipRule(frozenset({"xlsx"}))
        assert only_xlsx.hash_skipped(store.writer, "h_both") is False
        assert only_xlsx.hash_skipped(store.writer, "h_xlsx_only") is True
        assert only_xlsx.hash_skipped(store.writer, "h_noname") is False
        assert only_xlsx.hash_skipped(store.writer, "h_missing") is False
        assert only_xlsx.skipped_hashes(store.writer) == frozenset({"h_xlsx_only"})

        both = SkipRule(frozenset({"xlsx", "bin", "png"}))
        assert both.hash_skipped(store.writer, "h_both") is True
        assert both.hash_skipped(store.writer, "h_body") is False
        assert both.skipped_hashes(store.writer) == frozenset({"h_both", "h_xlsx_only"})
    finally:
        store.close()


def test_skip_rule_reads_config_and_normalizes(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    assert skip_rule(config) == SkipRule(frozenset())

    att = Attachments(skip_extensions=[".XLSX", "pdf", "xlsx"])
    assert att.skip_extensions == ["pdf", "xlsx"]

    config.set(SKIP_SETTING, [".XLSX", "pdf"])
    assert skip_rule(config) == SkipRule(frozenset({"pdf", "xlsx"}))

    with pytest.raises(ValueError):
        Attachments(skip_extensions=["a b"])
    with pytest.raises(ValueError):
        Attachments(skip_extensions=["12345678901"])
