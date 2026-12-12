"""실제 메일과 그 인용에서 복원한 메일 사이의 관계를 읽는다."""

import sqlite3

ELIGIBLE_MAIL_STATE = "('indexed','record_only')"
MAIL_STAMP = (
    "CASE WHEN m.is_restored THEN NULLIF(m.sent_at,'')"
    " ELSE COALESCE(NULLIF(m.received_at,''),NULLIF(m.sent_at,'')) END"
)

# 복원 메일을 싣는 인용 관계. `quoted_mail_id`는 긴 `text_md` 뒤의 칸이라 행에서 읽으면 본문 페이지를 모두
# 지나간다. 색인(`IS NOT NULL` 범위)으로 한 번만 모아 사슬을 따라간다. CROSS JOIN은 조인 순서를 고정한다.
_QUOTING = """
quoting(mail_id, restored_id) AS MATERIALIZED (
    SELECT b.mail_id, b.quoted_mail_id FROM body_block b
    CROSS JOIN mail r ON r.id=b.quoted_mail_id AND r.is_restored=1
    WHERE b.kind='quote' AND b.quoted_mail_id IS NOT NULL
)
"""

# UNION으로 같은 경로의 반복과 순환을 끊는다. 실제 원본을 가리키는 인용에서는 탐색을 멈춘다.
RESTORED_CARRIERS = (
    _QUOTING  # noqa: S608 - 고정 CTE
    + """,
restored_carrier(restored_id, carrier_id) AS (
    SELECT q.restored_id, q.mail_id FROM quoting q
    JOIN mail m ON m.id=q.mail_id AND m.is_restored=0
    UNION
    SELECT q.restored_id, c.carrier_id FROM restored_carrier c
    CROSS JOIN quoting q ON q.mail_id=c.restored_id
)
"""
)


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


def _carried_from(matching: str) -> str:
    """`matching` 메일과, 그중 실제 메일의 인용 사슬로 닿는 복원 메일(`carried`)의 CTE.

    (복원, 실제) 쌍은 인용 사슬 길이의 제곱으로 늘어나므로 만들지 않고 닿는 메일만 모은다.
    """
    return (
        f"WITH RECURSIVE matching(id) AS MATERIALIZED ({matching}),{_QUOTING},"  # noqa: S608
        " carried(id) AS ("
        "SELECT q.restored_id FROM matching c CROSS JOIN mail m ON m.id=c.id AND m.is_restored=0"
        " CROSS JOIN quoting q ON q.mail_id=c.id"
        " UNION SELECT q.restored_id FROM carried c CROSS JOIN quoting q ON q.mail_id=c.id)"
    )


def with_carrier_matches(matching: str) -> str:
    """조건 전체를 통과한 메일과 그 실제 메일에서 복원한 적격 메일의 합집합."""
    return (
        _carried_from(matching)  # noqa: S608
        + " SELECT id FROM matching UNION"
        + " SELECT c.id FROM carried c CROSS JOIN mail_status s ON s.mail_id=c.id"
        + f" WHERE s.state IN {ELIGIBLE_MAIL_STATE}"
    )


def _matching_since(stamp_parameter: str) -> str:
    return (
        "SELECT m.id FROM mail m JOIN mail_status s ON s.mail_id=m.id"  # noqa: S608
        f" WHERE s.state IN {ELIGIBLE_MAIL_STATE} AND ({MAIL_STAMP}) >= {stamp_parameter}"
    )


def eligible_since(stamp_parameter: str) -> str:
    """질문 읽기와 빌드에서 시작일만 적용할 때 쓰는 관계. 인자는 바인딩 식 또는 검증한 ISO 리터럴이다.

    다른 조회 안에 중첩하지 말고 단독으로 실행해 번호만 넘긴다. 중첩하면 SQLite가 조회마다 집합을 다시
    만들고, 바깥 조회에 따라 body_block을 반복 스캔하는 계획을 고른다(회사 규모 10초 이상).
    """
    return with_carrier_matches(_matching_since(stamp_parameter))


def restored_carried_since(stamp_parameter: str) -> str:
    """시작일을 통과한 적격 실제 메일이 실은 복원 메일. 복원 메일 자신의 등재 상태는 호출자가 거른다."""
    return _carried_from(_matching_since(stamp_parameter)) + " SELECT id FROM carried"  # noqa: S608
