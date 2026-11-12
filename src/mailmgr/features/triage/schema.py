"""선별 모듈이 소유한 표(데이터 모델 문서의 AI층 `triage_result`, 사용자 입력 표, 뷰 `mail_status`).

수집 모듈의 `mail`·`thread_member` 등은 읽기만 한다. 수집 마이그레이션 뒤에 적용한다.
"""

from __future__ import annotations

from mailmgr.core.store.db import Migration

TRIAGE_MIGRATIONS = [
    Migration(
        namespace="triage",
        version=1,
        sql="""
-- AI층: 규칙·스레드 상속·LLM·기본값 판정. 바뀌어도 지우지 않고 새 행을 더한다.
CREATE TABLE triage_result (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    state TEXT NOT NULL CHECK (state IN ('indexed', 'record_only', 'excluded')),
    decided_by TEXT NOT NULL CHECK (decided_by IN ('rule', 'llm', 'thread_inherit', 'default')),
    rule_id TEXT,
    confidence REAL,
    reason TEXT,
    ai_run_id INTEGER REFERENCES ai_run(id),
    decided_at TEXT NOT NULL
);
CREATE INDEX triage_result_mail ON triage_result(mail_id, id);

-- 사용자 입력: AI층을 다시 만들어도 남는다.
CREATE TABLE triage_override (
    mail_id INTEGER PRIMARY KEY REFERENCES mail(id),
    state TEXT NOT NULL CHECK (state IN ('indexed', 'record_only', 'excluded')),
    created_at TEXT NOT NULL
);

CREATE TABLE sender_rule (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL UNIQUE,           -- 소문자 주소(a@b.com) 또는 도메인(@b.com)
    state TEXT NOT NULL CHECK (state IN ('indexed', 'record_only', 'excluded')),
    created_at TEXT NOT NULL
);

CREATE TABLE decision_request (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('triage_sender')),
    group_key TEXT NOT NULL,                -- 묶는 기준(보낸 사람 주소)
    title TEXT NOT NULL,
    default_state TEXT NOT NULL CHECK (default_state IN ('indexed', 'record_only')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'expired')),
    created_at TEXT NOT NULL,
    shown_at TEXT,                          -- 판단함에 처음 보여 준 시각(하루 한도 계산)
    expires_at TEXT,                        -- 보여 준 뒤 7일
    closed_at TEXT
);
CREATE UNIQUE INDEX decision_request_open ON decision_request(kind, group_key) WHERE status = 'open';

CREATE TABLE decision_request_mail (
    request_id INTEGER NOT NULL REFERENCES decision_request(id),
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    reason TEXT,                            -- 묻게 된 이유(LLM 제외 후보, 낮은 확신도, 실패)
    PRIMARY KEY (request_id, mail_id)
);
CREATE INDEX decision_request_mail_mail ON decision_request_mail(mail_id);

CREATE TABLE decision_answer (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL UNIQUE REFERENCES decision_request(id),
    choice TEXT NOT NULL CHECK (choice IN ('indexed', 'record_only', 'excluded', 'other')),
    note TEXT,
    make_rule INTEGER NOT NULL DEFAULT 0,
    answered_at TEXT NOT NULL
);

-- 현재 등재 상태: 사용자 직접 지정 → 판단 응답 → 판정 최신 행
CREATE VIEW mail_status AS
SELECT m.id AS mail_id,
    COALESCE(
        (SELECT o.state FROM triage_override o WHERE o.mail_id = m.id),
        (SELECT a.choice FROM decision_answer a
            JOIN decision_request_mail rm ON rm.request_id = a.request_id
            WHERE rm.mail_id = m.id AND a.choice != 'other' ORDER BY a.id DESC LIMIT 1),
        (SELECT t.state FROM triage_result t WHERE t.mail_id = m.id ORDER BY t.id DESC LIMIT 1)
    ) AS state,
    CASE
        WHEN EXISTS (SELECT 1 FROM triage_override o WHERE o.mail_id = m.id) THEN 'user'
        WHEN EXISTS (SELECT 1 FROM decision_answer a
            JOIN decision_request_mail rm ON rm.request_id = a.request_id
            WHERE rm.mail_id = m.id AND a.choice != 'other') THEN 'decision'
        ELSE (SELECT t.decided_by FROM triage_result t WHERE t.mail_id = m.id ORDER BY t.id DESC LIMIT 1)
    END AS source
FROM mail m;
""",
    ),
    Migration(
        namespace="triage",
        version=2,
        sql="""
-- 알림 상태: 마지막 아침 알림 시각(그 뒤의 자동 제외를 다음 알림에 알린다)
CREATE TABLE triage_notice (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
""",
    ),
    Migration(
        namespace="triage",
        version=3,
        sql="""
CREATE TABLE user_rule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
    position INTEGER NOT NULL,
    conditions TEXT NOT NULL,
    exceptions TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('indexed','record_only','excluded')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX user_rule_order ON user_rule(position,id);
INSERT INTO user_rule(name,enabled,position,conditions,exceptions,state,created_at,updated_at)
SELECT '보낸 사람: ' || pattern, 1,
    ROW_NUMBER() OVER (ORDER BY (substr(pattern,1,1)='@'),id),
    json_array(json_object('kind','sender','values',json_array(pattern))), '[]',
    state,created_at,created_at FROM sender_rule;
""",
    ),
    Migration(
        namespace="triage",
        version=4,
        sql="""
-- mail 삭제 트랜잭션 안에서 소유 표의 외래 키를 정리한다. 비동기 purged 소비보다 먼저 필요하다.
CREATE TRIGGER triage_mail_delete BEFORE DELETE ON mail BEGIN
    DELETE FROM triage_result WHERE mail_id=OLD.id;
    DELETE FROM triage_override WHERE mail_id=OLD.id;
    DELETE FROM decision_request_mail WHERE mail_id=OLD.id;
END;
""",
    ),
]
