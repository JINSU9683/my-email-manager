---
type: ExecPlan
title: 가져오기 초기화·지금 AI 정리·마법사 안내·용어 구현
description: import-reset-design의 네 가지(새 데이터 폴더로 바꾸는 초기화와 다시 잇기, 시간대와 상관없는 AI 정리와 강제 종료 E2E, 마법사 다음 단계 목록, "해석"·"원천" 용어)를 작업 단위로 나눈 계획
status: completed
last_updated: 2026-11-30
---

# 가져오기 초기화·지금 AI 정리·마법사 안내·용어 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 설정의 버튼 하나로 가져온 메일을 버리고 설정·사용자 입력을 지킨 채 다시 가져오게 하고, AI 정리를 시간대 밖에서도 걸 수 있게 하며, 마법사 조건과 용어를 알아보기 쉽게 한다.

**Architecture:** 초기화는 요청 파일만 쓰고 서버를 종료 코드 75로 끝낸다. `serve.cmd`가 다시 띄우면 `mailmgr serve`가 실행 잠금보다 먼저 새 데이터 폴더를 만들어 바꾼다(`app/reset.py`). 사용자 입력은 새 DB의 `reset_mail_key`·`reset_carry`에 두고, 작업 스레드가 등재 판정 단계 직전마다 다시 잇는다(`app/reset_relink.py`). 지금 AI 정리는 지금 동기화 빌드 옵션 `ai_now`가 AI 정리 단계 인자 `ignore_window`로 내려간다.

**Tech Stack:** Python 3.12, FastAPI/uvicorn 0.54, SQLite(sqlite-vec), React+TS(Vite), pytest

**Spec:** [import-reset-design.md](../design-docs/import-reset-design.md)

## Global Constraints

- 사용자 문구는 한국어. 새 이름: "AI 정리"(옛 "해석"), 탭 "가져오기"·항목 "가져올 곳"(옛 "메일 원천"·"원천").
- 코드 이름(`interpretation.*`, `source`), API 경로, 설정 키, 로그 이벤트 이름은 바꾸지 않는다.
- 다시 켜기 종료 코드는 `75`. `serve.cmd`는 이때 환경 변수 `MAILMGR_RESTARTABLE=1`을 넘긴다.
- 옛 폴더 이름: `<데이터폴더>.before-reset-YYYYMMDD-HHMMSS`. 새로 만드는 폴더: `<데이터폴더>.reset-new`, 완료 표시 파일: `READY`. 요청 파일: `<데이터폴더>\reset-request.json`.
- 버릴 `setting` 키: `schedule.hourly_skipped`, `sync.last_notice_build`. 나머지 키는 남긴다.
- 메일 열쇠: `internet_message_id`를 먼저, 없으면 `search_key`. 둘 다 없으면 이을 수 없음으로 센다.
- 아직 잇지 않은 질문 출처의 메일 번호는 `-옛번호`.
- 자동 시험은 로컬 가짜 모델만 쓴다(외부 API 금지). Python은 `.venv`/`uv`만.
- 계층: app → features → core(import-linter). 새 코드는 `app/`에 둔다.

## Review Focus

1. **`--data-dir`가 상대 경로이거나 끝에 `\`가 있음**: 옛 폴더와 새 폴더가 같은 부모 폴더 안의 형제 폴더로 만들어져야 한다 → Task 1 `test_sibling_paths_for_trailing_separator`.
2. **처음 가져오기가 도는 중에 초기화 요청**: 서버가 빌드 도중 끝나도 바꾸기가 되고, 새 DB에는 옛 빌드가 없으며 새 처음 가져오기 하나만 있다 → Task 3 `test_reset_while_build_running_starts_one_new_initial`.
3. **버튼을 두 번 누르거나 탭 두 개에서 요청**: 요청 파일은 하나이고 바꾸기는 한 번만 한다 → Task 3 `test_reset_request_is_idempotent`.
4. **다시 가져온 메일 두 통이 같은 Message-ID를 가짐**: 번호가 가장 작은 메일에 한 번만 잇고, 두 번 붙이지 않는다 → Task 2 `test_duplicate_message_id_links_once`.
5. **1시간 수집이 도는 중에 지금 AI 정리를 누름**: 요청이 사라지지 않고 그 뒤 빌드로 남아 시간대 밖에서도 AI 정리를 한다 → Task 5 `test_ai_now_behind_running_build_is_kept`.

---

### Task 1: 새 데이터 폴더 만들기와 바꾸기 (`app/reset.py`)

**Files:**
- Create: `src/mailmgr/app/reset.py`
- Modify: `src/mailmgr/app/schema.py` (APP_MIGRATIONS에 `reset_mail_key`·`reset_carry` 추가)
- Test: `tests/test_reset.py`

**Interfaces:**
- Produces:
  - `REQUEST_FILE = "reset-request.json"`, `RESTART_EXIT = 75`
  - `KEEP_TABLES: frozenset[str]`, `CARRY_TABLES: frozenset[str]`, `DROP_TABLES: frozenset[str]`, `DROP_SETTINGS = frozenset({"schedule.hourly_skipped", "sync.last_notice_build"})`
  - `request_reset(data_dir: Path, *, now: str) -> bool` (새로 썼으면 True, 이미 있으면 False)
  - `pending_reset(data_dir: Path) -> bool`
  - `@dataclass(frozen=True) class ResetOutcome: backup: Path; unlinkable: int`
  - `class ResetBlocked(Exception)` (옛 폴더 이름 바꾸기 거부)
  - `apply_pending_reset(data_dir: Path, config_dir: Path | None, *, stamp: str) -> ResetOutcome | None` (`stamp`는 `YYYYMMDD-HHMMSS`, 할 일이 없으면 None)
  - `backups(data_dir: Path) -> list[tuple[str, int]]` (폴더 이름, 바이트), `delete_backup(data_dir: Path, name: str) -> None` (`*.before-reset-*` 형제 폴더만 지운다. 아니면 ValueError)
  - 새 DB 표: `reset_mail_key(old_mail_id INTEGER PRIMARY KEY, message_id TEXT, search_key TEXT, new_mail_id INTEGER)`, `reset_carry(id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('override','decision_mail','favorite')), old_mail_id INTEGER NOT NULL, payload TEXT NOT NULL DEFAULT '{}', applied_at TEXT)`
  - 새 DB 설정: `reset.start_initial` = `true`, `reset.last` = `{"at","backup","unlinkable"}`

- [ ] **Step 1: 실패하는 시험 작성** (`tests/test_reset.py`). 옛 데이터는 `open_store(tmp/"MailManager")`에 기존 시험 도우미(`tests/features/interpretation/test_recent.add_mail`, triage·qa·favorite 행 직접 삽입)로 만든다.
  - `test_every_table_is_classified`: 마이그레이션을 끝낸 빈 DB의 일반 표(`sqlite_%`·가상 표의 그림자 표 제외) 집합 == `KEEP_TABLES | CARRY_TABLES | DROP_TABLES`, 세 집합은 서로 겹치지 않음
  - `test_keep_tables_are_copied_and_positions_reset`: 끝난 뒤 `llm_endpoint`·`llm_stage`·`sender_rule`·`user_rule` 행이 같음; `source` 같은 id, `last_scan_at/file_size/file_mtime IS NULL`, `pending_locked`→`active`, `unregistered` 유지; `folder.last_sync_utc IS NULL`; `setting`에 `embedding.model`·`setup.completed_at`·`sync.fallback_pst`가 있고 `schedule.hourly_skipped`는 없음
  - `test_mail_data_is_dropped`: 새 DB의 `mail`·`mail_copy`·`thread`·`job`·`build` 행 0; 새 `blobs`·`okf` 비어 있음; 옛 폴더 `MailManager.before-reset-20261130-153000`에 옛 `mail.db`의 메일 수 그대로
  - `test_user_inputs_are_carried`: `triage_override` 1건 → `reset_carry(kind='override', payload={"state":"excluded"})`; 답한 `decision_request`·`decision_answer` 행 그대로, 열린 요청 없음, 묶인 메일 → `kind='decision_mail', payload={"request_id": n}`; 즐겨찾기 스레드의 구성원 메일마다 `kind='favorite', payload={"group": 옛스레드id}`; `qa_citation.mail_id`·`qa_turn_mail.mail_id`·`qa_citation_mail.mail_id` == `-옛번호`; `reset_mail_key`에는 입력이 가리킨 메일만 있음
  - `test_unlinkable_count`: Message-ID·search_key가 없는 메일의 override 1건 → `outcome.unlinkable == 1`
  - `test_eval_history_dropped`: `qa_eval_run` 행 0
  - `test_recovery_states` (parametrize 4개): ① 요청만 ② `.reset-new`(READY 없음, 쓰레기 파일 포함) ③ 데이터 폴더와 `.reset-new\READY`가 둘 다 있음 ④ 데이터 폴더 없음 + `.reset-new\READY` → 모두 같은 최종 상태(새 DB, 백업 하나, `.reset-new` 없음, 요청 파일은 백업 쪽에만)
  - `test_blocked_rename_keeps_old_data`: 옛 폴더 안 파일을 열어 둔 채 `apply_pending_reset` → `ResetBlocked`, 옛 `mail.db` 그대로, 요청 파일 남음, `.reset-new`는 READY와 함께 남음
  - `test_sibling_paths_for_trailing_separator`: `Path(str(tmp/"MailManager") + "\\")`로 불러도 백업이 `tmp`의 직계 형제
  - `test_no_request_returns_none`, `test_request_reset_is_idempotent`(두 번째는 False)
  - `test_delete_backup_only_deletes_backups`: 이름 `"../x"`·데이터 폴더 자신 → ValueError
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/test_reset.py -q` → ImportError
- [ ] **Step 3: 구현**
  - 새 DB는 `open_store(new_dir, config_dir)`로 만든다. 옛 DB는 `ATTACH 'file:…?mode=ro' AS old`(uri)로 붙여 keep 표를 공통 열만 `INSERT INTO main.t(cols) SELECT cols FROM old.t`로 옮긴다. `open_store`가 넣은 기본 행과 겹치면 옛 값이 이긴다(`INSERT OR REPLACE`). 단 `schema_migration`은 DROP으로 둔다.
  - QA 표 옮길 때 `mail_id`를 `-mail_id`로 바꾼다.
  - 순서와 꺼짐 복구는 설계 문서 "흐름 3"·"꺼짐·실패 복구" 표를 그대로 따른다. 실행 잠금(`core.jobs.lock.RunLock`)은 새 폴더를 만드는 동안만 잡고 이름 바꾸기 전에 푼다.
  - 이름 바꾸기 `PermissionError`·`OSError`는 `ResetBlocked`로 바꾼다.
- [ ] **Step 4: 통과 확인** — `uv run pytest tests/test_reset.py -q` → 모두 통과, `uv run lint-imports` 통과
- [ ] **Step 5: 커밋** — `feat: 가져오기 초기화의 새 데이터 폴더 만들기·바꾸기·복구`

### Task 2: 사용자 입력 다시 잇기 (`app/reset_relink.py`)

**Files:**
- Create: `src/mailmgr/app/reset_relink.py`
- Modify: `src/mailmgr/app/build/worker.py` (`triage.classify` 단계 잡을 만들거나 다시 돌리기 직전, `runner.submit` 부근 584행)
- Test: `tests/test_reset_relink.py`, `tests/test_build.py`

**Interfaces:**
- Consumes: Task 1의 `reset_mail_key`·`reset_carry`
- Produces: `relink(conn: sqlite3.Connection) -> int` (이번에 이은 행 수, 할 일이 없으면 표 두 개만 보고 0)

- [ ] **Step 1: 실패하는 시험 작성**
  - `test_override_is_applied_by_message_id`: carry override(`excluded`) + 새 메일(같은 Message-ID) → `relink`가 1 이상, `triage_override` 상태 `excluded`, `reset_mail_key.new_mail_id` 채워짐, `applied_at` 채워짐
  - `test_search_key_fallback`: Message-ID 없는 옛 메일이 같은 search_key의 새 메일로 이어짐
  - `test_decision_mail_relinked`: `decision_request_mail(request_id, 새id)` 생김
  - `test_favorite_when_any_member_returns`: 구성원 두 통 중 하나만 다시 들어와도 그 스레드가 즐겨찾기, 같은 그룹의 남은 행도 applied
  - `test_qa_ids_rewritten`: `-옛번호` → 새 번호(세 표 모두), 아직 없는 메일은 음수로 남음
  - `test_relink_is_idempotent`: 두 번째 호출은 0, 행 수 변화 없음
  - `test_duplicate_message_id_links_once`: 같은 Message-ID 새 메일 두 통 → 작은 id에만 이어짐
  - `tests/test_build.py::test_relink_runs_before_triage`: 가짜 처리기로 `triage.classify` 잡이 시작될 때 이미 `triage_override`가 있음(처리기가 시작 시점에 표를 읽어 기록)
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/test_reset_relink.py tests/test_build.py -q -k "relink or override or favorite or qa_ids or decision or search_key or duplicate"`
- [ ] **Step 3: 구현** — 아직 잇지 않은 `reset_mail_key` 행마다 `mail`에서 `internet_message_id`(없으면 `search_key`)가 같은 행을 `MIN(id)`로 찾는다. 종류별 적용 후 `applied_at`을 채운다. override는 `features.triage.service.set_override`가 아니라 같은 SQL로 넣는다(`publishing_changes` 이벤트는 등재 판정이 곧 돌므로 필요 없음). worker에서는 `step["kind"] == "triage.classify"`일 때 `with store.batch() as conn: relink(conn)`.
- [ ] **Step 4: 통과 확인** — 같은 명령 통과
- [ ] **Step 5: 커밋** — `feat: 초기화 뒤 다시 가져온 메일에 사용자 입력 다시 잇기`

### Task 3: 다시 켜기·시작 시 바꾸기·API·정기 실행 막기

**Files:**
- Modify: `src/mailmgr/app/cli.py:291-303` (`serve`: 바꾸기 → `uvicorn.Server` → 종료 코드)
- Modify: `src/mailmgr/app/server.py` (`app.state.request_restart`, lifespan에서 `reset.start_initial` 처리)
- Create: `src/mailmgr/app/reset_api.py` (라우터), server에 등록
- Modify: `src/mailmgr/app/build/run_cli.py` (`run_once`: 요청 파일이 있으면 기록만 하고 0)
- Modify: `serve.cmd`
- Test: `tests/test_reset_api.py`

**Interfaces:**
- Consumes: Task 1 전부
- Produces (HTTP):
  - `GET /api/reset` → `{"pending": bool, "restartable": bool, "data_dir": str, "data_bytes": int, "mails": int, "backups": [{"name","bytes"}], "last": {...}|null, "blocked": str|null}`
  - `POST /api/reset/import {"confirmed": true}` → `{"restarting": bool}` (`confirmed`가 아니면 400; 요청 파일을 쓰고, restartable이면 다시 켜기를 요청)
  - `POST /api/reset/backups/delete {"name": str}` → `{"status":"ok"}`
- `app.state.request_restart: Callable[[], None]`: CLI가 `uvicorn.Server`의 `should_exit = True`로 연결하고, 끝난 뒤 `RESTART_EXIT`로 끝낸다. 시험에서는 바꿔 끼운다.
- 바꾸기가 거부되면 CLI가 `<데이터폴더>\reset-error.json`(`{"at","message"}`)에 쓰고, `GET /api/reset`의 `blocked`가 그 문구를 돌려준다. 다음에 성공하면 파일을 지운다.

- [ ] **Step 1: 실패하는 시험 작성** (`tests/test_reset_api.py`, `TestClient(create_app(...), base_url="http://127.0.0.1:8765")`)
  - `test_reset_requires_confirmation`: `confirmed: false` → 400, 요청 파일 없음
  - `test_reset_request_writes_file_and_restarts`: `monkeypatch.setenv("MAILMGR_RESTARTABLE","1")`, `app.state.request_restart`를 기록 함수로 → 요청 파일 있음, 기록 1회, `restarting` True
  - `test_not_restartable_does_not_exit`: 환경 변수 없음 → `restarting` False, 재시작 호출 없음
  - `test_reset_request_is_idempotent`: 두 번 요청 → 파일 하나, 200 두 번
  - `test_reset_rejects_foreign_origin`: Origin `http://evil.test` → 403
  - `test_start_initial_after_swap`: Task 1로 바꾼 폴더에서 앱을 띄우면 `kind='initial'` 빌드가 하나 생기고 `reset.start_initial` 설정이 지워짐
  - `test_reset_while_build_running_starts_one_new_initial`: 옛 DB에 `running` 처음 가져오기가 있는 채 바꾸기 → 새 DB의 빌드는 새 `initial` 하나
  - `test_run_once_skips_when_reset_pending`: 요청 파일이 있으면 `run_once(..., "hourly")` == 0이고 DB의 `build` 행 수가 그대로(`request_server`는 False로 바꿔 끼움)
  - `test_serve_exits_with_restart_code`: `uvicorn.Server.run`을 바꿔 끼워 `request_restart`를 부르게 하면 `main(["serve", "--data-dir", …])`가 `SystemExit(75)`
  - `test_backups_listing_and_delete`: 백업 하나 → 목록에 이름·크기, 지우면 사라짐
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/test_reset_api.py -q`
- [ ] **Step 3: 구현**
  - `serve.cmd`: `stop-server.ps1` 뒤에 `set MAILMGR_RESTARTABLE=1`, `:start` 줄 → `uv run mailmgr serve %*` → `if errorlevel 75 if not errorlevel 76 goto start`, 마지막 줄 `exit /b %errorlevel%`. ASCII·CRLF 유지.
  - CLI `serve`는 `create_app` 전에 `apply_pending_reset`을 부른다(`stamp`는 로컬 시각). `ResetBlocked`는 `reset-error.json`에 쓰고 로그를 남긴 뒤 옛 데이터로 계속한다.
  - `data_bytes`는 데이터 폴더 전체 합이다. 크면 오래 걸리므로 `asyncio.to_thread`로 계산한다.
- [ ] **Step 4: 통과 확인** — `uv run pytest tests/test_reset_api.py tests/test_server_shutdown.py tests/test_run_cli_api.py -q`
- [ ] **Step 5: 수동 확인** — 임시 데이터 폴더와 포트 8799로 `serve.cmd --data-dir <tmp> --port 8799`를 띄우고 `POST /api/reset/import`를 보낸다. 서버가 75로 끝나 다시 뜨고, 옛 폴더가 `.before-reset-*`로 남고, `GET /api/health`가 200인지 확인한다(PowerShell `Start-Process`로 실행해 로그 파일로 확인).
- [ ] **Step 6: 커밋** — `feat: 초기화 요청·서버 다시 켜기(종료 코드 75)·시작 시 바꾸기`

### Task 4: 설정의 초기화 화면

**Files:**
- Create: `web/src/reset.tsx` (`export function ResetPanel()`)
- Modify: `web/src/build.tsx` (`SettingsView`의 고급 `details`에서 검색 색인 다시 만들기 위에 `<ResetPanel />`)

**Interfaces:**
- Consumes: Task 3 HTTP

- [ ] **Step 1: 구현** — 문구는 설계 문서 "흐름 1·5"를 따른다.
  - 화면에 보일 것:
    - 지울 것: 가져온 메일, 첨부, 검색 색인, AI 정리 결과
    - 남길 것: 설정, LLM 연결, 임베딩 모델, 가져올 곳, 규칙, 직접 고친 결정·즐겨찾기·질문 대화(같은 메일을 다시 가져오면 다시 이어짐)
    - 지금 메일 수, 데이터 크기(GB), 옛 데이터를 남길 폴더 이름
  - 확인 체크박스 "옛 데이터는 따로 남고 가져오기를 처음부터 다시 하는 데 동의합니다"와 "가져온 메일 초기화" 버튼을 둔다.
  - 누른 뒤:
    - `restarting`이면 "서버를 다시 켜는 중…"을 보이고 `/api/health`를 1초마다 확인한다. 응답하면 `window.location.reload()`.
    - 아니면 "서버를 끄고 serve.cmd로 다시 켜면 초기화합니다"를 보인다.
  - `blocked`가 있으면 오류 줄로, `last`가 있으면 "초기화 완료 · 날짜 · 다시 잇지 못한 입력 N개"로 보인다.
  - 백업 목록에 폴더별 크기와 "지우기"(확인 한 번)를 둔다.
- [ ] **Step 2: 확인** — `cd web && npm run lint && npm run typecheck && npm run build` 통과
- [ ] **Step 3: 커밋** — `feat: 설정에 가져온 메일 초기화와 옛 데이터 지우기`

### Task 5: 지금 AI 정리 (서버)

**Files:**
- Modify: `src/mailmgr/app/build/worker.py` (`enqueue` 127-131행 중복 처리, `_next_wave` 695-708행 단계 인자)
- Modify: `src/mailmgr/app/build/api.py:1014` (`/runs/{kind}`가 본문 `{"ai_now": bool}`을 받음, `sync`에만 허용하고 나머지 종류는 400)
- Modify: `src/mailmgr/features/interpretation/recent.py` (`run_batch`·`_open`·`_run_parallel`·`_run_batch`의 시간대 판단)
- Modify: `src/mailmgr/features/interpretation/signatures.py:81`
- Test: `tests/test_build.py`, `tests/features/interpretation/test_recent.py`, `tests/features/interpretation/test_signatures.py`

**Interfaces:**
- Produces:
  - `enqueue(store, "sync", params={"ai_now": True})`
  - 단계 인자 `{"ignore_window": True}`: AI 정리 단계는 `ctx.params.get("ignore_window")`가 참이면 시간대를 열린 것으로 본다.

- [ ] **Step 1: 실패하는 시험 작성**
  - `test_recent.py::test_ignore_window_interprets_outside_window`: 시간대 밖 시각(`Clock`)으로 `submit(RECENT, {"ignore_window": True})` → `deferred` False, 메일 AI 정리 완료. 인자 없이 돌리면 지금처럼 미룸
  - `test_signatures.py::test_ignore_window_runs_outside_window`: 같은 방식
  - `test_build.py::test_ai_now_sync_passes_ignore_window`: 가짜 처리기로 돌린 `ai_now` 빌드의 `interpretation.recent`·`interpretation.signatures` 잡 인자에 `ignore_window: True`. 보통 `sync`에는 없음
  - `test_build.py::test_ai_now_upgrades_queued_sync`: 시작 전 `sync`가 있으면 같은 빌드 id를 돌려주고 `params.ai_now` == True
  - `test_build.py::test_ai_now_behind_running_build_is_kept`: AI 정리 단계를 이미 붙인 `sync`가 running이면 새 빌드 id를 돌려주고 `queued`
  - `test_build.py::test_runs_api_rejects_ai_now_for_hourly`: `POST /api/runs/hourly {"ai_now": true}` → 400
- [ ] **Step 2: 실패 확인** — `uv run pytest tests/test_build.py tests/features/interpretation/test_recent.py tests/features/interpretation/test_signatures.py -q -k "ai_now or ignore_window"`
- [ ] **Step 3: 구현**
  - `RecentJob.run_batch` 시작에서 `self._ignore = bool(ctx.params.get("ignore_window"))`를 정한다. 시간대를 판단하는 세 곳(`_open`, `run_batch`의 병렬 분기, `_run_parallel`의 `deferred`)을 `self._window_open()` 하나로 모은다.
  - `enqueue`는 `ai_now`일 때 기존 `sync`에 `interpretation.recent` 단계가 없으면 그 빌드의 params를 올리고, 있으면 새 빌드를 넣는다.
- [ ] **Step 4: 통과 확인** — 같은 명령, 그리고 `uv run pytest tests/features/interpretation -q`
- [ ] **Step 5: 커밋** — `feat: 시간대와 상관없는 지금 AI 정리`

### Task 6: 지금 AI 정리 화면

**Files:**
- Modify: `web/src/build.tsx` (`InterpretationWindowPanel`의 `startNow` 조건 제거 → 늘 "지금 AI 정리"; `SourcesView`의 대기 줄 옆 버튼)

**Interfaces:**
- Consumes: `POST /api/runs/sync {"ai_now": true}` → `{"id": number|null}`

- [ ] **Step 1: 구현**
  - 두 곳 모두 `remaining_mails`가 0이면 버튼을 끈다. 시간대 칸은 `/sources`의 `interpretation.remaining_mails`를 함께 읽는다.
  - 결과 문구: "AI 정리를 시작했습니다(#id). 시간대와 상관없이 남은 메일을 모두 정리합니다. 진행은 가져오기 탭에서 볼 수 있습니다."
  - 진행 줄의 `deferred` 안내(`WindowHint`)에 "지금 AI 정리로 바로 시작할 수 있습니다"를 덧붙인다.
- [ ] **Step 2: 확인** — `cd web && npm run lint && npm run typecheck && npm run build`
- [ ] **Step 3: 커밋** — `feat: 가져오기 탭과 설정에 지금 AI 정리 버튼`

### Task 7: 강제 종료 뒤 이어 하기 E2E

**Files:**
- Create: `tests/e2e_serve_fake_llm.py` (자식 프로세스 시작 스크립트. pytest가 모으지 않게 `test_`로 시작하지 않는 이름)
- Create: `tests/test_ai_now_resume_e2e.py` (`@pytest.mark.timing`)

**Interfaces:**
- Consumes: Task 5 API
- 시작 스크립트 인자: `--data-dir`, `--config-dir`, `--port`, `--calls <파일>`, `--delay <초>`
  - `mailmgr.app.build.worker.gateway`를 `lambda s: LlmGateway(MemoryCredentialStore(), s.data_dir/"logs", SlowModels 같은 가짜)`로 바꿔 끼운 뒤 `uvicorn.run(create_app(...))`
  - 가짜 모델은 호출마다 `(stage, id)`를 `--calls` 파일에 한 줄씩 붙여 쓴다.
  - 설정 폴더의 AI 정리 단계는 `use_endpoint("company")` 방식으로 OpenAI 호환 연결을 가리키게 한다(동시 처리 칸 사용, GPU 대기 없음).
  - 시간대는 지금 시각을 뺀 1분 구간으로 저장한다.

- [ ] **Step 1: 시험 작성**
  - 준비: 메일 12통을 등재 판정까지 끝낸 데이터 폴더를 만든다(`add_mail` 도우미). 같은 내용을 두 폴더로 복사해, 하나는 끊지 않는 기준 실행, 하나는 끊는 실행에 쓴다.
  - `test_kill_during_ai_now_resumes` (parametrize `"kill"`, `"shutdown"`, `"pause"`):
    1. 자식을 띄우고 `/api/health`가 200이 될 때까지 기다린다.
    2. `POST /api/runs/sync {"ai_now":true}`
    3. 호출 파일이 3줄 이상이 되면 끊는다. `kill`은 `proc.kill()`, `shutdown`은 `POST /api/server/shutdown`, `pause`는 빌드 일시정지 뒤 다시 켜지 않고 `resume`.
    4. kill·shutdown이면 같은 인자로 자식을 다시 띄운다.
    5. `/api/builds/current`가 `done`이 될 때까지 기다린다(최대 120초).
  - 확인:
    - 기준 실행과 같다: `mail_interpretation`·`attachment_interpretation` 중 `status='done'` 수, `index_chunk` 수
    - `job_failure` 0
    - 호출 파일에서 같은 `(stage,id)`가 두 번 나온 횟수 ≤ 동시 처리 수(끊길 때 돌던 호출만 다시 부름)
    - 빌드 `state='done'`
  - 다 끝나면 자식을 끄고 포트를 놓는다.
- [ ] **Step 2: 실행** — `uv run pytest tests/test_ai_now_resume_e2e.py -m timing -n 0 -q` → 세 경우 통과. 실패하면 systematic-debugging으로 원인을 찾아 고친다(이어 하기 결함이면 그 고침도 이 작업에 포함).
- [ ] **Step 3: 커밋** — `test: 지금 AI 정리를 강제 종료·정상 종료·일시정지 뒤 이어 하는 E2E`

### Task 8: 마법사 "다음으로 가려면" 목록

**Files:**
- Modify: `web/src/build.tsx` (`SetupWizard`; 목록 컴포넌트 `NextChecklist`는 같은 파일)
- Modify: `web/src/llm-settings.tsx` (`Connections`에 `onOllamaSaved?: (saved: boolean) => void`; 228행의 조건 문장 삭제)
- Modify: `tests/test_setup_wizard_browser.py` (바뀐 문구가 있으면)

**Interfaces:**
- `NextChecklist({ items }: { items: { label: string; done: boolean; target?: string }[] })`, `id="wizard-next-conditions"`. 꺼진 "다음" 버튼은 `aria-describedby="wizard-next-conditions"`.

- [ ] **Step 1: 구현**
  - 단계별 항목과 문구는 설계 문서 3절 그대로 쓴다.
  - `target`은 그 칸의 `id`이며, 누르면 `scrollIntoView`한다. 각 칸에 `id`를 붙인다: 모델 고르기 `wizard-model`, Ollama 연결 `wizard-ollama`, PST 추가 `wizard-pst`, Outlook 폴더 `wizard-outlook`, 진행 `build-progress`.
  - 1단계는 "바로 다음으로 갈 수 있습니다(문제 항목이 있어도 됩니다)"이다.
  - 6단계는 목록 없이 지금 버튼을 그대로 둔다.
- [ ] **Step 2: 확인** — `cd web && npm run lint && npm run typecheck && npm run build`. 이어서 `MAILMGR_TEST_BROWSER=1 uv run pytest tests/test_setup_wizard_browser.py -n 0 -q` 통과(Chromium이 없으면 건너뛰고 보고에 적는다).
- [ ] **Step 3: 커밋** — `feat: 마법사에 다음 단계로 가는 조건 목록`

### Task 9: 용어 바꾸기

**Files:**
- Modify: `web/src/*.tsx` 중 "해석"·"원천"이 든 파일(약 37곳·18곳), `web/src/App.tsx:85,93`
- Modify: 서버가 화면에 보내는 문구(`src/mailmgr/app/**`의 한국어 응답·오류 문구 중 해당 단어)
- Modify: `docs/GLOSSARY.md`, `docs/product-specs/*.md`, `overview/index.html`, `C:\Users\jinsu\mailmgr-transfer\README-template.txt`

- [ ] **Step 1: 바꾸기** — 설계 문서 4절의 표를 따른다.
  - "해석" → "AI 정리", 단계 이름 → "이미지·첨부 설명"·"메일 요약"·"최근 메일부터 AI 정리"·"서명 정리"
  - "메일 원천" → "가져오기"(탭), "원천" → "가져올 곳", "Outlook 대체 원천" → "Outlook 대체 PST"
  - GLOSSARY에는 "AI 정리(옛 이름: 해석)", "가져올 곳(옛 이름: 원천)"을 적는다.
- [ ] **Step 2: 확인**
  - `rg -n "해석|원천" web/src` 결과가 0줄이거나, 남은 줄이 모두 코드 주석·식별자임을 확인한다.
  - `uv run pytest -q`(서버 문구를 기대하는 시험은 새 문구로 고친다)
  - `cd web && npm run lint && npm run typecheck && npm run build`
- [ ] **Step 3: 커밋** — `refactor: 화면 용어 "해석"→"AI 정리", "원천"→"가져오기·가져올 곳"`

### Task 10: 문서 동기화와 전체 검증

**Files:**
- Modify: `docs/design-docs/import-reset-design.md` (status `accepted`; 7절 E2E의 가짜 모델을 "자식 프로세스 안 가짜 게이트웨이"로 고침)
- Modify: `docs/design-docs/initial-build-design.md` (`serve.cmd` 다시 켜기 루프, 초기화 링크), `docs/design-docs/schedule-design.md` (지금 AI 정리)
- Modify: `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, `AGENTS.md`(실행 줄: `serve.cmd`는 종료 코드 75일 때 다시 켬)
- Modify: 이 계획 status `completed`, `docs/exec-plans/index.md`

- [ ] **Step 1: 문서 갱신** — 코드 확인 → ARCHITECTURE → overview 순서
- [ ] **Step 2: 전체 검증**
  - `uv run pytest -q`
  - `uv run pytest -m "slow and not timing" -q`
  - `uv run pytest -m timing -n 0 -q`
  - `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`
  - `cd web && npm run lint && npm run typecheck && npm run build`
  - 모두 통과해야 한다.
- [ ] **Step 3: 마무리 확인** — `graphify update .`, `git diff` 검토, 시크릿 검색
- [ ] **Step 4: 커밋** — `docs: 가져오기 초기화·지금 AI 정리·마법사 안내·용어 문서 동기화`
