"""실제 메일과 그 인용에서 복원한 메일 사이의 관계를 읽는다."""

import sqlite3

# UNION으로 같은 경로의 반복과 순환을 끊는다. 실제 원본을 가리키는 인용에서는 탐색을 멈춘다.
RESTORED_CARRIERS = """
restored_carrier(restored_id, carrier_id) AS (
    SELECT b.quoted_mail_id, b.mail_id FROM body_block b
    JOIN mail m ON m.id=b.mail_id AND m.is_restored=0
    JOIN mail r ON r.id=b.quoted_mail_id AND r.is_restored=1
    WHERE b.kind='quote'
    UNION
    SELECT b.quoted_mail_id, c.carrier_id FROM restored_carrier c
    JOIN body_block b ON b.mail_id=c.restored_id AND b.kind='quote'
    JOIN mail r ON r.id=b.quoted_mail_id AND r.is_restored=1
)
"""


def restored_carriers(conn: sqlite3.Connection) -> dict[int, set[int]]:
    carriers: dict[int, set[int]] = {}
    for restored_id, carrier_id in conn.execute(
        "WITH RECURSIVE " + RESTORED_CARRIERS + " SELECT * FROM restored_carrier"  # noqa: S608
    ):
        carriers.setdefault(restored_id, set()).add(carrier_id)
    return carriers
