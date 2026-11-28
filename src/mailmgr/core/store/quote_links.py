"""실제 메일과 그 인용에서 복원한 메일 사이의 관계를 읽는다."""

import sqlite3

ELIGIBLE_MAIL_STATE = "('indexed','record_only')"
MAIL_STAMP = (
    "CASE WHEN m.is_restored THEN NULLIF(m.sent_at,'')"
    " ELSE COALESCE(NULLIF(m.received_at,''),NULLIF(m.sent_at,'')) END"
)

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


def representative_carriers(conn: sqlite3.Connection) -> dict[int, int]:
    result: dict[int, int] = {}
    for restored, carrier in conn.execute(
        "WITH RECURSIVE "  # noqa: S608 - 고정 CTE
        + RESTORED_CARRIERS
        + " SELECT c.restored_id,c.carrier_id FROM restored_carrier c JOIN mail m ON m.id=c.carrier_id"
        " ORDER BY NULLIF(m.sent_at,'') IS NULL,m.sent_at,m.id"
    ):
        result.setdefault(restored, carrier)
    return result


def with_carrier_matches(matching: str) -> str:
    """조건 전체를 통과한 메일과 그 실제 메일에서 복원한 적격 메일의 합집합."""
    return (
        f"WITH RECURSIVE {RESTORED_CARRIERS}, matching(id) AS MATERIALIZED ({matching})"  # noqa: S608
        " SELECT id FROM matching UNION"
        " SELECT c.restored_id FROM restored_carrier c"
        " JOIN matching m ON m.id=c.carrier_id"
        " JOIN mail_status s ON s.mail_id=c.restored_id"
        f" WHERE s.state IN {ELIGIBLE_MAIL_STATE}"
    )


def eligible_since(stamp_parameter: str) -> str:
    """질문 읽기와 빌드에서 시작일만 적용할 때 쓰는 관계. 인자는 바인딩 식 또는 검증한 ISO 리터럴이다."""
    return with_carrier_matches(
        "SELECT m.id FROM mail m JOIN mail_status s ON s.mail_id=m.id"  # noqa: S608
        f" WHERE s.state IN {ELIGIBLE_MAIL_STATE} AND ({MAIL_STAMP}) >= {stamp_parameter}"
    )
