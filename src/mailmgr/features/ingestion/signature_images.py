"""저장한 본문 조각에서 서명 위치에만 쓰인 이미지 해시를 식별한다."""

import re
import sqlite3
from collections import Counter

from mailmgr.features.ingestion.domain.signatures import signature_of
from mailmgr.features.ingestion.domain.signoff_images import repeated_signoff, signoff_images

_IMAGE = re.compile(r"!\[[^\]\n]*\]\(img:([0-9a-f]{64})\)")


def _image_counts(text: str) -> Counter[str]:
    return Counter(_IMAGE.findall(text))


def _quote_signature(text: str, linked: str, anchors: tuple[str, ...]) -> str:
    signature = signature_of(text, anchors)
    # 저장된 원본 서명에는 마이그레이션이 모르는 사용자 지정 앵커도 반영돼 있다.
    if len(linked) > len(signature) and (text == linked or text.endswith("\n" + linked)):
        return linked
    return signature


def save_signature_images(conn: sqlite3.Connection, mid: int, anchors: tuple[str, ...] = ()) -> None:
    body, signature = conn.execute(
        "SELECT new_body_md,signature_md FROM mail_body WHERE mail_id=?", (mid,)
    ).fetchone()
    total = _image_counts(body)
    signed = _image_counts(signature)
    for text, linked in conn.execute(
        "SELECT b.text_md,COALESCE(q.signature_md,'') FROM body_block b"
        " LEFT JOIN mail_body q ON q.mail_id=b.quoted_mail_id WHERE b.mail_id=? AND b.kind='quote'",
        (mid,),
    ):
        if "(img:" in text:
            total.update(_image_counts(text))
            signed.update(_image_counts(_quote_signature(text.rstrip(), linked.strip(), anchors)))
    counts = conn.execute(
        "SELECT blob_hash,count(*) FROM body_image WHERE mail_id=? GROUP BY blob_hash", (mid,)
    ).fetchall()
    own = signoff_images(body, signature)
    rows = []
    for digest, count in counts:
        if signed[digest] >= count and signed[digest] == total[digest]:
            rows.append((mid, digest))
        elif _repeated_signoff(conn, digest):
            rows.append((mid, digest))
            if digest in own:
                # 이 메일로 반복이 처음 성립했을 수 있다: 먼저 저장된 메일들의 기록도 더한다.
                conn.execute(
                    "INSERT OR IGNORE INTO signature_image(mail_id,blob_hash)"
                    " SELECT DISTINCT i.mail_id,i.blob_hash FROM body_image i"
                    " JOIN mail_body b ON b.mail_id=i.mail_id WHERE i.blob_hash=? AND i.mail_id<>?",
                    (digest, mid),
                )
    conn.executemany("INSERT INTO signature_image(mail_id,blob_hash) VALUES (?,?)", rows)


def _repeated_signoff(conn: sqlite3.Connection, digest: str) -> bool:
    """같은 보낸 사람이 서로 다른 글의 메일들에서 이 그림을 맺음 자리에 썼는가(그림 서명)."""
    contexts = []
    for sender, body, signature in conn.execute(
        "SELECT lower(COALESCE(m.sender_address,'')),b.new_body_md,b.signature_md FROM mail_body b"
        " JOIN mail m ON m.id=b.mail_id"
        " WHERE b.mail_id IN (SELECT mail_id FROM body_image WHERE blob_hash=?) AND instr(b.new_body_md,?)>0",
        (digest, digest),
    ):
        text = signoff_images(body, signature).get(digest)
        if text is not None:
            contexts.append((sender, text))
            if repeated_signoff(contexts):
                return True
    return False


def backfill_signature_images(conn: sqlite3.Connection) -> None:
    for (mid,) in conn.execute(
        "SELECT b.mail_id FROM mail_body b"
        " WHERE EXISTS (SELECT 1 FROM body_image i WHERE i.mail_id=b.mail_id)"
    ):
        save_signature_images(conn, mid)
