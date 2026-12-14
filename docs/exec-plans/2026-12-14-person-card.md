---
type: Execution Plan
title: 인물 카드와 사람 탭 구현
description: 서명 첫 사용 시각, 기본 카드(코드)·상세 카드(LLM 단계 person_card, 사람당 한 번·입력 상한·새 메일만 갱신), 사람 API와 사람 탭 화면, 호출 수 검증까지의 작업 순서
status: completed
last_updated: 2026-12-14
---

# 인물 카드와 사람 탭 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 사람 탭에서 사람마다 인물 카드(이력 표·함께한 스레드, 기준 이상이면 LLM 업무 요약·역할)와 주고받은 메일을 보인다.

**Architecture:** 기본 카드는 app 계층 읽기 포트가 요청 때 SQL로 만든다. 상세 카드는 interpretation 모듈의 새 작업 `interpretation.person_cards`가 해석 시간대에 LLM 단계 `person_card`로 만들어 `person_card`·`person_card_role` 표에 저장한다(서명 정리 작업 `interpretation.signatures`와 같은 틀). 서명 첫 사용 시각은 ingestion 소유 `contact_signature.first_at`에 더한다.

**Tech Stack:** Python 3.12, SQLite, FastAPI, React(web/), pytest·Playwright, 가짜 모델.

**Spec:** [인물 카드와 사람 탭](../design-docs/person-card-design.md) — 수치·형식·결정의 정본. 계획과 어긋나면 설계를 따르고 조정자에게 묻는다.

## Global Constraints

- 작업 폴더: `C:\Users\jinsu\orca\workspaces\24. my_email_manager\person-card`(브랜치 `person-card`). 공유 폴더(`projects\24. my_email_manager`)는 읽지도 고치지도 않는다. push·master 병합 금지.
- 사용자·조정자에게 쓰는 글은 한국어.
- 자동 시험은 가짜 모델만. 외부 LLM(nvidia 등) 호출 금지. 평가 문항·holdout을 보고 규칙·문구를 맞추지 않는다.
- LLM 입력은 메일 요약(`mail_interpretation.summary`)만. 메일 원문·첨부 글을 넣지 않는다.
- 수치(정확히): 상세 기준 `people.detail_min_direct` 기본 5(1~100), 입력 상한 `people.input_chars` 기본 12,000, 업무 요약 500자 이내 개조식, 역할 40자 안팎 한 줄, 스레드 처음 15개 표시.
- 자동 발신 제외: 보낸 메일이 모두 등재 판정 기록 전용·제외, 또는 주소 앞부분에 `noreply`·`no-reply`·`donotreply`·`mailer-daemon`·`postmaster` 포함.
- "나" = `profile.addresses`. "나에게 직접" = 받는 사람(To, `recipient.kind='to'`)에 내 주소.
- 기간 표기는 년-월(`2026-08`, `2026-07 ~ 2026-08`, 끝이 지금이면 `2026-08 ~`).
- API는 [응답성 지침](../responsiveness-policy.md)을 따른다(루프에서 DB 읽지 않음).
- 코드를 고친 뒤 `graphify update .`. 매 Task 끝 `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports`와 그 Task 시험.

## Review Focus

1. **내 주소가 여러 개·대소문자 다름**: `profile.addresses` 둘 중 하나로만 받은 메일도 "나에게 직접"으로 센다 → Task 2 `test_direct_count_any_of_my_addresses_case_insensitive`.
2. **내 주소가 비어 있음**(프로필 미설정): 사람 탭은 기본 카드만 보이고 상세 대상 0, 오류 없음 → Task 2 `test_no_profile_addresses_means_no_detail`.
3. **보낸 메일이 제외로 바뀜**: 나중에 제외된 메일은 함께한 스레드·통수에서 빠지고, 그 스레드에 남은 메일이 없으면 역할 줄도 숨는다 → Task 2 `test_excluded_mail_leaves_card`.
4. **요약이 아직 없는 메일**: 상세 카드는 그 사람을 다음 차례로 미루고 빈 요약으로 부르지 않는다 → Task 4 `test_waits_for_mail_summaries`.
5. **모델이 모르는 스레드 번호·빈 요약을 돌려줌**: 입력에 없던 `thread_id` 역할은 버리고, 요약이 빈 출력은 형식 오류로 다시 시도 → Task 4 `test_rejects_unknown_threads_and_empty_summary`.

---

### Task 1: 서명 첫 사용 시각

**Files:**
- Modify: `src/mailmgr/features/ingestion/schema.py`(마이그레이션: `contact_signature.first_at TEXT`), `src/mailmgr/features/ingestion/contacts.py`(`refresh_contacts`·`backfill_contacts`)
- Test: `tests/features/ingestion/test_contacts.py`

**Interfaces:**
- Produces: `contact_signature.first_at` — 그 주소가 그 서명 글을 처음 쓴 메일 시각(보낸 시각, 없으면 받은 시각). 새 메일 저장 때 더 이른 값이면 갱신. 마이그레이션이 기존 메일로 한 번 채우고, 못 찾으면 `last_at`.

- [x] **Step 1: 실패하는 시험** — `test_first_at_tracks_earliest_use`(같은 서명 3통, 가운데 날짜 메일을 마지막에 저장해도 `first_at`은 가장 이른 날짜), `test_backfill_first_at`(마이그레이션 뒤 채워짐, 못 찾으면 `last_at`).
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/ingestion/test_contacts.py -v` FAIL.
- [x] **Step 3: 구현** — 위 Interfaces.
- [x] **Step 4: 통과 확인** — 같은 명령 PASS.
- [x] **Step 5: 커밋** — `73064f6f` `feat: 주소록 서명에 처음 쓴 시각을 더한다`

### Task 2: 기본 카드 읽기(코드)

**Files:**
- Create: `src/mailmgr/app/people_read.py`(읽기 포트), `src/mailmgr/features/interpretation/domain/person_history.py`(이력 줄 만들기, 순수), `src/mailmgr/features/interpretation/person_targets.py`(상세 대상·자동 발신 판정 SQL)
- Test: `tests/test_people_read.py`, `tests/features/interpretation/test_person_history.py`

**Interfaces:**
- Produces (`domain/person_history.py`):
  - `@dataclass(frozen=True) class SigPoint: at: str; org: str; dept: str; title: str; name: str`
  - `@dataclass(frozen=True) class HistoryRow: start: str; end: str | None; name: str; team: str; title: str` (`start`·`end`는 `YYYY-MM`, 끝이 지금이면 `None`)
  - `history_rows(points: Sequence[SigPoint]) -> list[HistoryRow]` — 시각 순, 빈 칸은 앞 값 이어 쓰기, 팀 = 기관+부서 붙임, 같음 비교는 주소록 설계 3절 규칙(공백·`|`·대소문자 무시, 포함 관계, 번갈아 쓴 서명·다른 글자 종류는 변경 아님).
- Produces (`app/people_read.py`):
  - `@dataclass class PersonSummary: address; name; org; dept; title; direct: int; sent: int; detail: bool`
  - `@dataclass class ThreadLine: thread_id: int; title: str; start: str; end: str; has_card: bool; role: str | None`
  - `@dataclass class PersonCard: summary: PersonSummary; first: str; last: str; thread_count: int; history: list[HistoryRow]; work_summary: list[str] | None; threads: list[ThreadLine]`
  - `PeopleReader(conn, my_addresses: frozenset[str], min_direct: int)` 메서드: `list(q: str, sort: Literal["direct","name","recent"], cursor: str | None, limit: int = 50) -> tuple[list[PersonSummary], str | None]`, `card(address: str) -> PersonCard | None`, `mails(address: str, cursor: str | None, limit: int = 20)`(보낸·받은 대상 메일, 방향 표시).
- Produces (`features/interpretation/person_targets.py`): `is_automatic(conn, address: str) -> bool`, `direct_counts(conn, my_addresses: frozenset[str]) -> dict[str, int]`, `detail_targets(conn, my_addresses: frozenset[str], min_direct: int) -> list[str]`. app 읽기 포트와 Task 4 작업이 이것만 쓴다(규칙 한 곳).

- [x] **Step 1: 실패하는 시험** — `test_history_rows_ignores_blank_title`(선임·빈칸·선임·책임 → 두 줄), `test_history_rows_joins_org_dept`(기관·부서를 달리 나눈 두 서명이 한 팀), `test_card_threads_only_sent`(받기만 한 스레드 없음, 최근 순, 기간 년-월), `test_direct_count_any_of_my_addresses_case_insensitive`, `test_no_profile_addresses_means_no_detail`, `test_excluded_mail_leaves_card`, `test_automatic_sender_not_detail`(결재 알림형 주소 22통이어도 `detail=False`).
- [x] **Step 2: 실패 확인** — 두 시험 파일 FAIL.
- [x] **Step 3: 구현** — 대상 메일 범위는 기존 질문 읽기와 같은 등재 범위 조건을 쓴다(복원 메일 제외).
- [x] **Step 4: 통과 확인** — PASS.
- [x] **Step 5: 커밋** — `55b05998` `feat: 인물 기본 카드와 사람 목록을 읽는다`

### Task 3: 사람 API

**Files:**
- Create: `src/mailmgr/app/people_api.py`
- Modify: `src/mailmgr/app/server.py`(`include_router`), `src/mailmgr/core/config/models.py`(설정 `people.detail_min_direct`, `people.input_chars`), `src/mailmgr/app/config_export.py`
- Test: `tests/test_people_api.py`

**Interfaces:**
- Consumes: `PeopleReader`.
- Produces: `GET /api/people?q=&sort=direct|name|recent&cursor=` → `{"items":[PersonSummary…], "next": cursor}`; `GET /api/people/{address}` → `PersonCard`(JSON, 없으면 404); `GET /api/people/{address}/mails?cursor=` → `{"items":[{"id","subject","at","direction":"sent"|"received"}], "next"}`. 검색 `q`는 기존 사람 색인(`person_fts`, 임베딩 준비됐으면 `person_vec`)을 쓴다.
- 모든 경로는 요청 스레드에서 읽기 연결로 읽는다. 목록의 통수 집계는 짧게 캐시한다(기존 StaleCache 등 응답성 지침의 틀).

- [x] **Step 1: 실패하는 시험** — 세 경로 왕복, 정렬, 커서, 404, 설정 저장·검증(0·101 거부), 이벤트 루프 가드(`tests/test_event_loop_guard.py`의 방식으로 새 경로가 루프를 막지 않음).
- [x] **Step 2: 실패 확인** — FAIL.
- [x] **Step 3: 구현**.
- [x] **Step 4: 통과 확인** — `uv run pytest tests/test_people_api.py tests/test_event_loop_guard.py -q` PASS.
- [x] **Step 5: 커밋** — `8ab0f9a7` `feat: 사람 목록·인물 카드·주고받은 메일 API를 더한다`

### Task 4: 상세 카드 LLM 단계와 작업

**Files:**
- Create: `src/mailmgr/features/interpretation/person_cards.py`, `src/mailmgr/prompts/person_card.md`, `src/mailmgr/prompts/person_card.retry.md`
- Modify: `src/mailmgr/features/interpretation/schema.py`(표 2개), `src/mailmgr/core/llm/defaults.py`(`StageConfig("person_card", …)` — `thread_card`와 같은 기본 연결·모델, `response_format="json"`), `src/mailmgr/core/llm/config.py:514`(`_FOLLOWS`에 `"person_card": "thread_card"`), `src/mailmgr/app/assembly.py`(작업 등록), `src/mailmgr/app/build/worker.py:51-57,845`(`interpretation.signatures` 옆 순서: 메일 해석 다음)
- Test: `tests/features/interpretation/test_person_cards.py`

**Interfaces:**
- Produces:
  - 표 `person_card(address PK, status CHECK IN ('done','failed'), summary_md, covered_mail_id, input_hash, model, ai_run_id, format, hidden INTEGER DEFAULT 0, created_at, updated_at)`, `person_card_role(address, thread_id, role, updated_mail_id, PRIMARY KEY(address, thread_id))`.
  - `PERSON_CARDS = "interpretation.person_cards"`, `PersonCardsJob`(`signatures.py`의 `SignaturesJob`과 같은 `_OutsideCalls` 틀, 해석 시간대·멈춤·동시 처리 규칙 동일).
  - 입력 조립 `person_input(conn, address, *, since_mail_id: int | None, budget: int) -> list[PersonChunk]` — 스레드 오래된 것부터 예산 단위 묶음. 고칠 때는 `since_mail_id` 뒤 메일이 있는 스레드만 + 지난 카드.
  - 출력 검증: `{"summary": [str…], "roles": {str(thread_id): str}}`. 요약 합계 500자 초과·빈 요약은 형식 오류. 입력에 없던 스레드 역할은 버린다.
  - 저장: 고칠 때는 입력에 든 스레드의 `person_card_role`만 바꾼다.
  - 대상: `detail_targets`(Task 2)이면서 (카드 없음 또는 `covered_mail_id` 뒤 요약 끝난 새 보낸 메일 있음). 기준 밖이 된 사람은 `hidden=1`.
- 실패 항목 다시 시도(`retry_failed`)에 `interpretation.person_cards`를 더한다.

- [x] **Step 1: 실패하는 시험**(가짜 모델)
  - `test_first_build_one_call_per_person`(상한 안 3명 → 호출 3)
  - `test_over_budget_split_and_continue`(입력 30,000자 사람 → 3번 호출, 각 입력 ≤ 12,000자, 두 번째부터 앞 카드 포함)
  - `test_update_sends_only_new_mails_and_keeps_other_roles`(한 스레드에만 새 메일 → 입력에 그 스레드만, 다른 역할 글자 그대로)
  - `test_waits_for_mail_summaries`, `test_rejects_unknown_threads_and_empty_summary`
  - `test_automatic_and_below_threshold_get_no_call`
  - `test_daily_person_updates_not_more_than_thread_card_updates`(하루 새 메일 시뮬레이션: 다시 만든 인물 카드 수 ≤ 다시 만든 스레드 카드 수)
  - `test_window_and_stop_respected`
- [x] **Step 2: 실패 확인** — FAIL.
- [x] **Step 3: 구현** — 프롬프트는 개조식 업무 요약(첫 줄 맡은 일, 시기별 주요 일 `YYYY-MM`, 마지막 줄 "최근: …") 500자 이내, 역할 40자 안팎 한 줄. 평가 문항·측정 DB 사례를 예시로 넣지 않는다(일반 예시만).
- [x] **Step 4: 통과 확인** — 같은 파일과 `uv run pytest tests/features/interpretation tests/test_build.py -q` PASS.
- [x] **Step 5: 커밋** — `7110bdcc` `feat: 상세 인물 카드를 해석 시간대에 LLM으로 만든다`

### Task 5: 카드에 상세 내용 잇기

**Files:**
- Modify: `src/mailmgr/app/people_read.py`(`work_summary`·`role` 채우기, `hidden` 카드 제외), `src/mailmgr/app/build/api.py`(설정 → AI 단계 목록에 `person_card`가 보이는지 확인)
- Test: `tests/test_people_read.py`(추가)

- [x] **Step 1: 실패하는 시험** — `test_card_includes_summary_and_roles_when_detail`, `test_hidden_card_not_shown_but_kept`(기준 아래 → 숨김, 다시 넘으면 같은 행 이어 씀), `test_llm_stage_listed`.
- [x] **Step 2~4** — FAIL 확인 → 구현 → PASS.
- [x] **Step 5: 커밋** — `96a43ac7` `feat: 인물 카드에 업무 요약과 스레드 역할을 잇는다`

### Task 6: 사람 탭 화면

**Files:**
- Create: `web/src/people.tsx`
- Modify: `web/src/App.tsx`(탭 `사람`, 해시 `#people`·`#people/{주소}`, 왼쪽 메뉴), 설정 화면(두 설정 값), `web/src/index.css` 또는 기존 workspace 스타일
- Test: `tests/test_people_browser.py`

**Interfaces:**
- Consumes: Task 3 API.
- Produces: 설계 5절 배치. 왼쪽 목록(검색·정렬·상세 표시), 오른쪽 카드(머리, **이력 표: 기간·팀·직책**, 업무 요약 개조식, 함께한 스레드 표: 기간·스레드·역할, 처음 15개 + 더 보기), 아래 주고받은 메일 최근 20통과 메일함 참여자 필터 링크(기존 메일함 해시 형식). 스레드 제목은 카드가 있으면 `#cards/{thread_id}` 링크.

- [x] **Step 1: 실패하는 브라우저 시험** — 목록·검색·카드·더 보기·메일함 링크·해시로 바로 열기·상세 없는 사람은 요약/역할 칸 없음.
- [x] **Step 2: 실패 확인** — `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 PLAYWRIGHT_BROWSERS_PATH=0 uv run pytest -n 0 -m "slow or not slow" tests/test_people_browser.py` FAIL.
- [x] **Step 3: 구현** — 기존 `useRemote`·`request`·탭 패턴을 따른다.
- [x] **Step 4: 통과 확인** — PASS, `cd web && npm run lint && npm run typecheck`.
- [x] **Step 5: 커밋** — `95576ed2` `feat: 사람 탭과 인물 카드 화면을 더한다`

### Task 7: 문서·검증·호출 수 측정

**Files:**
- Modify: `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, `docs/exec-plans/index.md`, 이 계획(`status`·결과), 설계 `status: accepted`, [주소록 설계](../design-docs/address-book-design.md)(`first_at` 한 줄), [도구 설명 모음](../design-docs/agent-qa-tools.md)은 바뀐 도구가 없으면 그대로

- [x] **Step 1: 문서** — 코드 확인 → ARCHITECTURE → overview 순서. CHANGELOG 한 항목.
- [x] **Step 2: 전체 시험 단계** — `uv run pytest`: 4,655 passed / 0 failed / 194 skipped; `uv run pytest -m "slow and not timing" -rs`: 51 passed / 0 failed / 4 skipped; `uv run pytest -m timing -n 0 -rs`: 74 passed / 0 failed / 9 skipped; 브라우저 전체: 162 passed / 0 failed / 1 skipped.
- [x] **Step 3: 호출 수 측정** — `v1.4.0-bl1213` 사본(`person-card-check/data`, 빈 설정, 받는 사람 To 최다 주소를 "나"로 적용, LLM 미호출): 주소록 116명·기본 카드 108명, 상세 대상 자동 발신 제외 전 28명 → 자동 발신 5명 제외 → 23명, 입력 글자 수 합계 73,896자(중앙값 2,794자·최대 9,635자), 예상 호출 23회(전원 12,000자 이내 1회), 받기만 한 스레드 누출 0건, 같은 DB `ai_run`의 `thread_card` 971회 + `thread_card_detail` 532회 = 1,503회(예상 호출은 스레드 카드 호출의 1.53%).
- [x] **Step 4: 커밋과 보고** — `docs: 인물 카드 구현 상태를 문서에 맞춘다`.
