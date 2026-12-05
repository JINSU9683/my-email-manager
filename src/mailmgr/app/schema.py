"""조립 계층이 소유하는 사용자 입력과 운영 상태 표."""

from mailmgr.core.store import Migration

APP_MIGRATIONS = [Migration("app", 1, "CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT NOT NULL);")]

APP_MIGRATIONS.append(
    Migration(
        "app",
        2,
        """
CREATE TABLE build (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('initial','pst_add','retry','rebuild_index')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);
CREATE TABLE build_step (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    UNIQUE(build_id, seq)
);
CREATE INDEX build_queue ON build(state, id);
""",
    )
)


# 기존 빌드·단계·작업 번호와 FK를 보존하며 종류 제약을 확장한다.
APP_MIGRATIONS.append(
    Migration(
        "app",
        3,
        """
CREATE TABLE build_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('initial','pst_add','retry','rebuild_index','hourly','nightly','sync')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);
INSERT INTO build_new SELECT * FROM build;
CREATE TABLE build_step_new (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build_new(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    result TEXT,
    UNIQUE(build_id, seq)
);
INSERT INTO build_step_new(id,build_id,seq,kind,params,job_id)
    SELECT id,build_id,seq,kind,params,job_id FROM build_step;
DROP TABLE build_step;
DROP TABLE build;
ALTER TABLE build_new RENAME TO build;
ALTER TABLE build_step_new RENAME TO build_step;
CREATE INDEX build_queue ON build(state, id);
""",
    )
)

APP_MIGRATIONS.append(
    Migration(
        "app",
        4,
        """
CREATE TABLE build_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN
        ('initial','pst_add','retry','rebuild_index','hourly','nightly','sync','rules')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);
INSERT INTO build_new SELECT * FROM build;
CREATE TABLE build_step_new (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build_new(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    result TEXT,
    UNIQUE(build_id, seq)
);
INSERT INTO build_step_new SELECT * FROM build_step;
DROP TABLE build_step;
DROP TABLE build;
ALTER TABLE build_new RENAME TO build;
ALTER TABLE build_step_new RENAME TO build_step;
CREATE INDEX build_queue ON build(state,id);
""",
    )
)

APP_MIGRATIONS.append(Migration("app", 5, "ALTER TABLE build ADD COLUMN pause_reason TEXT;"))

APP_MIGRATIONS.append(
    Migration(
        "app",
        6,
        """
CREATE TEMP TABLE wave_upgrade_build AS SELECT id,kind FROM build
 WHERE kind IN ('initial','pst_add','hourly','nightly','sync')
 AND state IN ('queued','running','paused','failed') AND COALESCE(json_extract(params,'$.wave_scope'),0)<2;
CREATE TEMP TABLE wave_upgrade_step AS SELECT s.id,s.job_id FROM build_step s
 JOIN wave_upgrade_build b ON b.id=s.build_id
 WHERE s.kind IN ('ingestion.normalize','triage.classify','attachments.extract','attachments.office',
 'interpretation.recent','interpretation.files','interpretation.mails','ingestion.okf_render','search.index');
UPDATE job SET state='failed',error='물결 적재 전환으로 취소됨',
 params=json_set(params,'$.cancelled',json('true'))
 WHERE state!='done' AND id IN (SELECT job_id FROM wave_upgrade_step);
DELETE FROM build_step WHERE id IN (SELECT id FROM wave_upgrade_step);
INSERT INTO build_step(build_id,seq,kind,params)
 SELECT b.id,COALESCE((SELECT MAX(seq)+1 FROM build_step WHERE build_id=b.id),0)
 +CAST(j.key AS INTEGER),j.value,
 CASE WHEN j.value='ingestion.normalize' THEN json_object('wave',1,'wave_limit',
 CASE b.kind WHEN 'hourly' THEN 50 ELSE 200 END)
 ELSE json_object('wave',1) END
 FROM wave_upgrade_build b,json_each('["ingestion.normalize","triage.classify","attachments.extract",
 "attachments.office","ingestion.okf_render","search.index"]') j;
UPDATE build SET params=json_set(json_remove(params,
 '$.wave_mail_ids','$.wave_total_mails','$.completed_mails'),
 '$.wave_mode',json('true'),'$.wave_scope',2,'$.wave_size',CASE kind WHEN 'hourly' THEN 50 ELSE 200 END,
 '$.waves_completed',0,'$.waves_done',json('false')) WHERE id IN (SELECT id FROM wave_upgrade_build);
DROP TABLE wave_upgrade_build;
DROP TABLE wave_upgrade_step;
""",
    )
)

# CHECK 제약을 확장하면서 단계 번호와 작업 FK, 진행 결과를 그대로 보존한다.
APP_MIGRATIONS.append(
    Migration(
        "app",
        7,
        """
CREATE TABLE build_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN
        ('initial','pst_add','retry','rebuild_index','hourly','nightly','sync','rules')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed','cancelled')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    pause_reason TEXT
);
INSERT INTO build_new SELECT * FROM build;
CREATE TABLE build_step_new (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build_new(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    result TEXT,
    UNIQUE(build_id, seq)
);
INSERT INTO build_step_new SELECT * FROM build_step;
DROP TABLE build_step;
DROP TABLE build;
ALTER TABLE build_new RENAME TO build;
ALTER TABLE build_step_new RENAME TO build_step;
CREATE INDEX build_queue ON build(state,id);
""",
    )
)

APP_MIGRATIONS.append(
    Migration(
        "app",
        8,
        "CREATE TABLE thread_card_favorite ("
        "thread_id INTEGER PRIMARY KEY REFERENCES thread(id) ON DELETE CASCADE);",
    )
)

# 가져오기 초기화 뒤 사용자 입력을 같은 메일(Message-ID·search_key)에 다시 잇는다(가져오기 초기화 설계).
APP_MIGRATIONS.append(
    Migration(
        "app",
        9,
        """
CREATE TABLE reset_mail_key (
    old_mail_id INTEGER PRIMARY KEY,
    message_id TEXT,
    search_key TEXT,
    new_mail_id INTEGER
);
CREATE TABLE reset_carry (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('override', 'decision_mail', 'favorite')),
    old_mail_id INTEGER NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    applied_at TEXT
);
CREATE INDEX reset_carry_open ON reset_carry(applied_at, old_mail_id);
""",
    )
)

# 인용 진단의 다시 파싱 빌드(수집 설계 "인용 진단에서 다시 파싱"). 7과 같은 방식으로 CHECK만 넓힌다.
APP_MIGRATIONS.append(
    Migration(
        "app",
        10,
        """
CREATE TABLE build_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN
        ('initial','pst_add','retry','rebuild_index','hourly','nightly','sync','rules','quote_reparse')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed','cancelled')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    pause_reason TEXT
);
INSERT INTO build_new SELECT * FROM build;
CREATE TABLE build_step_new (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build_new(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    result TEXT,
    UNIQUE(build_id, seq)
);
INSERT INTO build_step_new SELECT * FROM build_step;
DROP TABLE build_step;
DROP TABLE build;
ALTER TABLE build_new RENAME TO build;
ALTER TABLE build_step_new RENAME TO build_step;
CREATE INDEX build_queue ON build(state,id);
""",
    )
)

# 같은 빌드·단계 형식에서 스레드 병합 결과의 갱신 종류를 더한다.
APP_MIGRATIONS.append(
    Migration(
        "app",
        11,
        APP_MIGRATIONS[-1].sql.replace("'quote_reparse')", "'quote_reparse','thread_merge_refresh')"),
    )
)
