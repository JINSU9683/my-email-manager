---
type: Execution Plan
title: 주소록과 사람 찾기 구현
description: 가져오기 때 주소록, 서명 칸 나누기 LLM 단계와 서명 해시 저장, 주소록 키워드·임베딩 색인, find_people 새 출력, list_mails 완전한 주소 정확 일치의 작업별 체크리스트
status: active
last_updated: 2026-11-28
---

# 주소록과 사람 찾기 구현

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `find_people`이 가져오기 때 만든 주소록과 그 키워드·임베딩 색인으로 사람을 찾고, 서명 글 대신 기관·부서·직함과 관련 스레드 두 개를 보이게 한다.

**Architecture:** 주소록 표는 ingestion이 메일을 정규화할 때 갱신한다. 서명 → 칸 나누기는 interpretation의 새 작업 `interpretation.signatures`가 서명 해시마다 한 번 LLM으로 하고(실패·연결 없음은 규칙), 색인은 search의 `IndexJob`이 첨부 이름 색인과 같은 방식으로 맞춘다. 질문 쪽은 `QaReader`가 세 표를 SQL로 읽어 칸을 합치고, 기능끼리 공유하는 순수 함수는 `mailmgr.core.contacts`에 둔다(기능 모듈끼리 import 금지 계약).

**Tech Stack:** Python 3.12, SQLite(fts5, sqlite-vec), KURE-v3 임베딩, LangChain 메시지·`LlmGateway`, pytest(가짜 모델·가짜 임베딩).

**Spec:** [docs/design-docs/address-book-design.md](../design-docs/address-book-design.md)

## Global Constraints

- 자동 시험은 가짜 LLM·가짜 임베딩(`tests/features/search/conftest.py`의 `FakeEmbedding`)만 쓴다. 외부 API는 부르지 않는다.
- 커밋은 사용자가 요청할 때만 한다. 작업마다 `uv run pytest`(관련 파일)와 `uv run ruff check .`·`uv run ruff format --check .`·`uv run mypy`·`uv run lint-imports`를 통과시킨다.
- 작업 사본 파일은 CRLF다. 고칠 때 줄바꿈을 바꾸지 않는다(`sed -i` 금지).
- 코드를 고친 뒤 `graphify update .`를 돌린다.
- 번호 표기: 스레드는 `thread:번호`(DB 번호). 메일 표기(`#1096` → `mail:1096`)는 이번 범위 밖이다. 사람은 번호 없이 주소로 가리킨다.
- 출력에 서명 원문·서명 날짜·"다른 서명"·보낸/받은 통수·마지막 날짜를 보이지 않는다.
- 서명 칸 나누기는 해석 시간대(`interpretation.window`)를 따른다.
- 로컬 프록시 키는 diff에 들어가지 않는다(키 앞부분으로 `git diff`를 검사해 0건).

## Review Focus

- 받는 사람으로만 나온 주소(배포 목록 `ptd-all@`)는 칸·스레드 줄 없이 이름으로 찾아진다 → Task 5 `test_recipient_only_address_has_no_fields_or_threads`.
- LLM이 없고 서명이 영문·낯선 형식이면 규칙이 이름·전화·주소를 칸에 넣지 않고 비워 둔다 → Task 1 `test_rule_split_leaves_unknown_lines_out`.
- 주소록 색인 표가 아직 없거나(재색인 전 DB) 임베딩이 준비되지 않으면 키워드로, 색인 표가 없으면 `contact` 표 글자 찾기로 답한다 → Task 5 `test_contacts_without_person_index_fall_back_to_contact_table`.
- 아무 뜻도 안 맞는 질의("xyz")는 벡터가 가장 가까운 사람을 늘 돌려주더라도 거리 상한으로 "맞는 사람 없음"이 된다 → Task 5 `test_far_vector_candidates_are_dropped`.
- 가져오기 시작일보다 이른 메일·대상 밖 메일에만 나온 주소와 그 메일의 서명·스레드는 보이지 않는다 → Task 5 `test_contacts_follow_target_scope`.

---

### Task 1: 공용 서명 함수 (`mailmgr.core.contacts`)

**Files:**
- Create: `src/mailmgr/core/contacts.py`
- Modify: `src/mailmgr/features/qa/domain/people.py` (서명 정리 함수를 core로 옮기고 이 파일은 core를 쓴다)
- Test: `tests/core/test_contacts.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class SignatureFields: org: str = ""; dept: str = ""; title: str = ""`
  - `signature_hash(signature: str) -> str` — 앞뒤 공백을 지우고 줄마다 `strip`한 글의 sha256 hex.
  - `signature_lines(signature: str, names: Sequence[str]) -> list[str]` — 지금 `qa/domain/people.py`의 정리 규칙(이미지·전화·주소·`--`·맺음 문장·이름·"드림" 제거) 그대로, 줄 목록으로 돌려준다.
  - `is_own_signature(signature: str, names: Sequence[str]) -> bool` — 서명 안에 `^(이름)\s*(드림|올림|배상)$` 꼴 줄이 있는데 그 이름이 `names`의 어느 것과도 다르면 거짓. 그런 줄이 없으면 참.
  - `split_signature_rule(signature: str, names: Sequence[str]) -> SignatureFields`
  - `merge_fields(entries: Sequence[tuple[SignatureFields, str | None, int]]) -> tuple[SignatureFields, dict[str, int]]` — 항목은 (칸, 쓴 시각, 메일 번호). 칸마다 비지 않은 값 중 시각이 가장 늦은 것, 두 번째 값은 칸 이름(`org`·`dept`·`title`) → 그 메일 번호.

- [ ] **Step 1: 실패하는 시험을 쓴다**

```python
def test_other_persons_closing_line_is_not_own_signature():
    sig = "김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀"   # 평가 DB 999번(최민재의 FW)
    assert not is_own_signature(sig, ["최민재"])
    assert is_own_signature(sig, ["김도윤"])
    assert is_own_signature("볼트모빌리티㈜ 품질보증팀", ["김서연"])

def test_rule_split_reads_org_dept_title():
    got = split_signature_rule("팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀", ["이수연"])
    assert got == SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장")

def test_rule_split_leaves_unknown_lines_out():
    got = split_signature_rule("Jane Doe\nT. 031-000-1234\njane@x.example\nSeoul, Korea", ["Jane Doe"])
    assert got == SignatureFields()

def test_merge_takes_latest_non_empty_value_per_field():
    newest = (SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", ""), "2026-09-01T00:00:00Z", 1096)
    older = (SignatureFields("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장"), "2026-08-11T00:00:00Z", 900)
    fields, evidence = merge_fields([older, newest])
    assert fields.title == "팀장" and evidence == {"org": 1096, "dept": 1096, "title": 900}

def test_signature_hash_ignores_outer_and_line_spaces():
    assert signature_hash(" A팀 \n B ") == signature_hash("A팀\nB")
```

- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/core/test_contacts.py -q` / Expected: ImportError(`mailmgr.core.contacts` 없음)
- [ ] **Step 3: 구현한다.** 규칙: 줄은 `signature_lines`가 남긴 것을 ` / `·` | `로 더 쪼갠 조각. 기관 = `㈜`·`(주)`·`주식회사`·`Co.,`·`Inc`·`Ltd`를 담은 조각, 부서 = `팀|실|파트|본부|센터|그룹|부|Team|Dept`로 끝나는 조각(여럿이면 공백으로 이음, 기관 조각에 함께 있으면 기관 말을 뗀 나머지), 직함 = `TITLES` 목록(사원·주임·대리·과장·차장·부장·책임·선임·수석·연구원·책임연구원·선임연구원·수석연구원·책임매니저·매니저·팀장·실장·파트장·본부장·센터장·상무·전무·이사·대표·Manager·Engineer·Director·Leader)과 같은 조각. `qa/domain/people.py`의 `signature_lines`·`SIGNATURE_*`는 지우고 core를 import한다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/core/test_contacts.py tests/features/qa/test_people.py -q` / Expected: PASS

### Task 2: 주소록 표와 가져오기 때 갱신 (ingestion)

**Files:**
- Modify: `src/mailmgr/features/ingestion/schema.py` (`Migration("ingestion", 8, …)`)
- Create: `src/mailmgr/features/ingestion/contacts.py`
- Modify: `src/mailmgr/features/ingestion/normalize.py` (`Normalizer.normalize`의 `mail_body` INSERT 뒤, `_restored_mail`의 `mail_body` INSERT 뒤, `NormalizeJob.run_batch` 첫머리)
- Test: `tests/features/ingestion/test_contacts.py`

**Interfaces:**
- Consumes: Task 1 `signature_hash`, `is_own_signature`
- Produces (표):
  - `contact(id INTEGER PRIMARY KEY, address TEXT UNIQUE NOT NULL, names TEXT NOT NULL DEFAULT '[]')` — 주소는 소문자, `names`는 그 주소로 나온 표시 이름 JSON 목록(자주 쓴 것 먼저, 최대 5).
  - `contact_signature(address TEXT NOT NULL, sig_hash TEXT NOT NULL, signature TEXT NOT NULL, last_at TEXT, mail_id INTEGER NOT NULL REFERENCES mail(id) ON DELETE CASCADE, PRIMARY KEY(address, sig_hash))` — 같은 서명을 다시 쓰면 `last_at`·`mail_id`를 더 늦은 메일로 바꾼다. 인덱스 `contact_signature_hash ON contact_signature(sig_hash)`.
- Produces (함수): `refresh_contacts(conn: sqlite3.Connection, mail_id: int) -> None`, `backfill_contacts(conn: sqlite3.Connection) -> int`(채운 주소 수)

- [ ] **Step 1: 실패하는 시험을 쓴다** (`tests/features/ingestion/conftest.py`의 기존 저장소 픽스처로 메일을 넣고 정규화한다)
  - `test_sender_and_recipients_become_contacts`: 보낸 사람·받는 사람·참조 주소가 소문자로 한 줄씩, 이름이 `names`에 들어간다.
  - `test_own_signature_is_kept_with_latest_mail`: 같은 서명을 두 메일에서 쓰면 한 줄이고 `mail_id`가 늦은 메일이다.
  - `test_forwarded_signature_of_another_person_is_skipped`: 본문 끝이 `"김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀"`인 최민재의 FW 메일은 `contact_signature`에 줄이 없다.
  - `test_backfill_fills_existing_mails_once`: 표를 비운 저장소에서 `NormalizeJob` 한 묶음을 돌리면 기존 정규화 메일로 채워지고, 다시 돌려도 줄 수가 같다.
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/ingestion/test_contacts.py -q` / Expected: FAIL(`no such table: contact`)
- [ ] **Step 3: 구현한다.** `refresh_contacts`는 그 메일의 `sender_*`와 `recipient`(to·cc) 주소를 `INSERT … ON CONFLICT DO UPDATE`로 넣고, `names`는 그 주소의 이름을 `mail`·`recipient`에서 다시 세어 쓴다. 보낸 사람 서명은 `mail_body.signature_md`가 비지 않고 `is_own_signature(signature, 보낸 사람 이름들)`이면 넣는다. `backfill_contacts`는 `contact`가 비어 있고 `mail_body`가 있으면 모든 정규화 메일에 `refresh_contacts`를 한다. `NormalizeJob.run_batch`가 첫 묶음에서 부른다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/ingestion -q` / Expected: PASS

### Task 3: 서명 칸 나누기 작업 (interpretation)

**Files:**
- Modify: `src/mailmgr/features/interpretation/schema.py` (`Migration("interpretation", 7, …)`)
- Create: `src/mailmgr/features/interpretation/domain/signatures.py`, `src/mailmgr/features/interpretation/signatures.py`, `src/mailmgr/prompts/signature_fields.md`
- Modify: `src/mailmgr/core/llm/defaults.py` (단계 `signature_fields`), `src/mailmgr/app/assembly.py` (`SIGNATURES: SignaturesJob(...)`), `src/mailmgr/app/build/worker.py` (`PIPELINE`·`WAVE_PIPELINE`·물결 뒤 단계 목록), `web/src/build.tsx`·`web/src/health.tsx` (단계 이름 `'interpretation.signatures': '서명 정리'`)
- Modify: `tests/core/prompt_hashes.json` (새 프롬프트 해시)
- Test: `tests/features/interpretation/test_signatures.py`, `tests/test_build.py`(단계 순서)

**Interfaces:**
- Consumes: Task 1 `SignatureFields`, `split_signature_rule`; Task 2 `contact_signature`
- Produces:
  - 표 `signature_fields(sig_hash TEXT PRIMARY KEY, org TEXT NOT NULL DEFAULT '', dept TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', method TEXT NOT NULL CHECK(method IN ('llm','rule')), status TEXT NOT NULL CHECK(status IN ('done','failed')), model TEXT, ai_run_id INTEGER, prompt_version TEXT, updated_at TEXT NOT NULL)`
  - `parse_signature_reply(text: str) -> SignatureFields` — JSON `{"org","dept","title"}`(null·없는 키는 빈 글, 칸마다 60자 이하, 그 밖의 키·형식은 `ValueError`)
  - `SIGNATURES = "interpretation.signatures"`, `class SignaturesJob(_OutsideCalls)`; 생성자 `(llm: LlmGateway | None, release, *, window: InterpretationWindow, acquire_model=None, clock=…)`
  - 단계 기본값 `StageConfig("signature_fields", "ollama", "gemma4:e4b", system_prompt=package_prompt("signature_fields"), max_tokens=256, num_ctx=4096)`

- [ ] **Step 1: 실패하는 시험을 쓴다** (가짜 게이트웨이는 `tests/features/interpretation`의 기존 가짜를 쓴다)
  - `test_each_signature_hash_is_split_once`: 두 주소가 같은 서명이면 LLM을 한 번 부르고 `signature_fields` 한 줄(`method='llm'`, `status='done'`)이다. 다시 돌리면 부르지 않는다.
  - `test_failed_reply_keeps_rule_values_and_retry_replaces_them`: 잘못된 JSON이면 규칙 값으로 `method='rule'`, `status='failed'`; `retry_failed=True`로 다시 돌려 성공하면 `method='llm'`.
  - `test_without_gateway_rule_values_are_saved_as_done`: 게이트웨이 없음 → `method='rule'`, `status='done'`.
  - `test_outside_window_defers_without_calls`: 시간대 밖이면 호출 없이 `BatchResult(done=True)`이고 커서에 `"deferred": True`.
  - `test_parse_signature_reply_rejects_extra_keys_and_long_values`
  - `test_pipeline_runs_signatures_after_recent_and_not_in_waves`: `PIPELINE`에서 `interpretation.recent` 바로 뒤, `WAVE_PIPELINE`에는 없음, 물결 뒤 단계 목록에 있음.
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/interpretation/test_signatures.py -q` / Expected: ImportError
- [ ] **Step 3: 구현한다.** 대상: `contact_signature`의 해시 중 `signature_fields`에 없거나 (`retry_failed`이고 `status='failed'`)인 것, 한 묶음 1개. 입력 메시지는 `{"name": 그 주소의 첫 이름, "signature": 서명 원문}` JSON 한 개. 프롬프트는 "서명에서 기관·부서·직함만 JSON으로, 없으면 null, 이름·전화·주소·인사말은 넣지 않는다"를 담는다. 시간대 확인과 `deferred` 커서는 `RecentJob`과 같은 뜻으로 한다. `build/api.py`의 단계 목록은 `PIPELINE`을 따르므로 이름만 더한다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/interpretation tests/test_build.py tests/core -q` / `cd web && npm run lint && npm run typecheck` / Expected: PASS

### Task 4: 주소록 색인 (search)

**Files:**
- Modify: `src/mailmgr/features/search/schema.py` (`Migration("search", 11, …)`), `src/mailmgr/features/search/service.py` (`IndexJob`에 `_person_targets`·`_person_changes`·`_sync_people`, 준비 단계 `_prepared_people`)
- Create: `src/mailmgr/features/search/people.py`
- Test: `tests/features/search/test_people_index.py`

**Interfaces:**
- Consumes: Task 1 `merge_fields`, `SignatureFields`; Task 2·3 표
- Produces:
  - 표 `person_index(id INTEGER PRIMARY KEY, address TEXT UNIQUE NOT NULL, input_hash TEXT NOT NULL, embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL)`, `person_fts USING fts5(words, grams, content='', tokenize='unicode61')`, `person_vec USING vec0(person_id INTEGER PRIMARY KEY, embedding float[1024] distance_metric=cosine)`
  - `person_vector_text(name: str, fields: SignatureFields) -> str` = 비지 않은 값만 `" · "`로 이은 `이름 · 기관 · 부서 · 직함`
  - `keyword_people(conn, query: str, *, tokenizer=None, limit: int = 20) -> list[str]`(주소, bm25 순), `nearest_people(conn, vector: Sequence[float], *, limit: int = 20) -> list[tuple[str, float]]`(주소, 코사인 거리), `person_index_ready(conn) -> bool`
  - `class PeopleMatcher` — `__init__(conn, embedding: Embedding | None, *, tokenizer=None, ready_wait=15.0)`, `keyword(query, limit=20) -> list[str]`, `similar(query, limit=20) -> list[tuple[str, float]]`(임베딩 없음·준비 안 됨·색인 없음이면 `[]`, `FilenameMatcher.similar`와 같은 대기 규칙)

- [ ] **Step 1: 실패하는 시험을 쓴다** (`FakeEmbedding`, 기존 `indexer` 픽스처)
  - `test_index_run_builds_person_rows_from_contacts_and_fields`: 색인 실행 뒤 `person_index`에 대상 메일에 나온 주소마다 한 줄, 벡터 글이 `"이수연 · 볼트모빌리티㈜ · 파워트레인개발실 PE팀 · 팀장"`.
  - `test_unchanged_people_are_not_reembedded`: 두 번째 실행에서 임베딩 호출 수 0. 서명 칸이 바뀐 주소만 다시 만든다.
  - `test_keyword_and_vector_candidates`: `keyword_people(conn, "PE팀")`이 그 주소를 돌려주고, `nearest_people`이 (주소, 거리)를 돌려준다.
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/search/test_people_index.py -q` / Expected: FAIL
- [ ] **Step 3: 구현한다.** 대상 주소 = 대상 메일(등재·기록 전용)에 보낸 사람·받는 사람·참조로 나온 `contact`. 이름은 `names[0]`, 칸은 그 주소의 `contact_signature` × `signature_fields`(없으면 `split_signature_rule`)를 `merge_fields`로 합친다. FTS 낱말은 이름들 + 주소 @ 앞부분 + 칸, 키워드·조각 규칙은 `filename_expression`과 같다. 동기화·준비·FTS 통째 다시 채우기는 `_sync_filenames`를 따른다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/search -q` / Expected: PASS

### Task 5: 질문 읽기 포트의 주소록 (`QaReader.contacts`)

**Files:**
- Modify: `src/mailmgr/features/qa/domain/people.py` (`PersonRecord`·`rank_people`·`signature_variants`를 `ContactRecord`·`merge_candidates`로 바꾼다), `src/mailmgr/features/qa/ports.py` (`QaReadPort.people` → `contacts`·`contact`), `src/mailmgr/app/qa_read.py` (`people`·`_person` 지우고 `contacts`·`contact`), `src/mailmgr/app/qa.py` (`QaReader(..., people=PeopleMatcher(conn, embedding))`), `tests/features/qa/fakes.py`
- Test: `tests/features/qa/test_read_port.py`, `tests/features/qa/test_people.py`

**Interfaces:**
- Consumes: Task 4 `PeopleMatcher`, Task 1 `merge_fields`
- Produces:
  - `@dataclass(frozen=True) class ContactRecord: address: str; name: str; org: str = ""; dept: str = ""; title: str = ""; evidence: Mapping[str, int] = {}; recent_thread: tuple[int, str] | None = None; busiest_thread: tuple[int, str] | None = None`
  - `merge_candidates(keyword: Sequence[str], vector: Sequence[tuple[str, float]], exact: Sequence[str], *, max_distance: float = PERSON_MAX_DISTANCE, k: int = 60) -> list[str]` — `exact`를 앞에, 나머지는 RRF(1/(k+순위)) 합 순. `max_distance`를 넘는 벡터 후보는 버린다. `PERSON_MAX_DISTANCE = 0.5`(평가 DB 탐침으로 Task 8에서 다시 정한다).
  - `QaReadPort.contacts(query: str, limit: int) -> tuple[list[ContactRecord], int]`(보일 사람, 맞은 전체 수), `QaReadPort.contact(address: str) -> ContactRecord | None`
  - 관련 스레드: 대상 메일 중 그 주소가 보낸 메일의 스레드. `recent_thread`는 보낸 시각이 가장 늦은 스레드, `busiest_thread`는 보낸 수가 가장 많은 스레드(같으면 최근), 둘이 같으면 그다음으로 많이 보낸 스레드, 없으면 `None`. 값은 (스레드 번호, 스레드 제목).

- [ ] **Step 1: 실패하는 시험을 쓴다** (`test_read_port.py`의 실제 저장소 픽스처)
  - `test_contacts_rank_exact_name_first`: "이수연 책임"에서 이수연이 첫째(직함 "책임"인 다른 사람보다 앞).
  - `test_contacts_find_by_department_and_title`: "PE팀 팀장"이 그 사람을 찾는다.
  - `test_contact_fields_are_merged_per_field_with_evidence`
  - `test_related_threads_recent_and_busiest`(같으면 다음으로 많이 보낸 스레드)
  - `test_recipient_only_address_has_no_fields_or_threads`
  - `test_contacts_without_person_index_fall_back_to_contact_table`: `person_index`가 없으면 `contact.names`·주소의 글자 포함으로 찾는다.
  - `test_far_vector_candidates_are_dropped`(`test_people.py`, `merge_candidates` 단위)
  - `test_contacts_follow_target_scope`: 가져오기 시작일보다 이른 메일에만 나온 주소는 없고, 그 메일의 서명·스레드도 쓰지 않는다.
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/qa/test_read_port.py tests/features/qa/test_people.py -q` / Expected: FAIL
- [ ] **Step 3: 구현한다.** 정확 일치 = 질의가 완전한 주소이거나 질의 낱말 하나가 `names` 중 하나와 같음. 칸·근거·스레드는 `self.cte`(대상 범위)의 메일만 써서 계산한다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/qa -q` / Expected: PASS

### Task 6: `find_people` 새 출력과 설명

**Files:**
- Modify: `src/mailmgr/features/qa/filter_tools.py` (`find_people`), `src/mailmgr/features/qa/tools.py` (`find_people` 스펙), `tests/features/qa/test_tools.py` (출력 시험, 스키마 해시)
- Test: `tests/features/qa/test_tools.py`

**Interfaces:**
- Consumes: Task 5 `contacts`·`contact`·`ContactRecord`
- Produces: 출력 형식(설계 6절)

```
조회 조건 [n]: 사람 찾기 "PE팀 팀장" · 3명            (잘렸으면 "· 12명 중 8명", 없으면 "· 맞는 사람 없음")
나: 박지훈 <jihoon.park@voltmobility.example> · 볼트모빌리티㈜ · 파워트레인개발실 PE팀 · 책임
1. 이수연 <suyeon.lee@voltmobility.example> · 볼트모빌리티㈜ · 파워트레인개발실 PE팀 · 팀장
   최근 보낸 스레드: thread:475 [주간] PE팀 주간 회의 결과 (9월 1주)
   가장 많이 보낸 스레드: thread:240 [YK4] 게이트 드라이버 공용 검토 회의 소집 알림
외 4명
도메인: voltmobility.example 8명
제목·본문에 이 말이 나온 메일의 바깥 도메인: hangyeol-pt.example 17통, …
```

- 근거 장부 `columns=["name","address","org","dept","title","evidence_mail_id","recent_thread","busiest_thread"]`, `mail_ids`는 칸 근거 메일 번호들.
- 도구 설명·인자 설명 초안(사용자 확인 뒤 확정):
  - 설명: "이름·부서·직함·기관·주소 일부로 메일에 나온 사람을 찾아 주소, 기관·부서·직함, 그 사람이 최근 보낸 스레드와 가장 많이 보낸 스레드를 본다. 나는 따로 한 줄로 보인다. 찾은 주소는 list_mails의 sender·recipient·to에 그대로 넣고, 동명이인은 주소로 가린다"
  - `query`: "찾을 말. 이름(이수연), 부서·직함(PE팀 팀장), 기관(한결), 주소 일부(suyeon). 여러 낱말이면 함께 맞는 사람부터"
  - `limit`: "보일 사람 수"

- [ ] **Step 1: 실패하는 시험을 쓴다**
  - `test_find_people_shows_fields_and_threads_not_signatures`: 출력에 `thread:475`·`팀장`이 있고 `서명`·`보낸 메일`·`통(`이 없다.
  - `test_find_people_without_threads_has_no_thread_lines`
  - `test_find_people_description_mentions_threads_and_address_use`
  - 스키마 해시 시험의 두 해시를 새 값으로 바꾸고 날짜 주석을 단다(계산 명령은 `test_main_tools_other_than_sh_keep_their_baseline_schemas` 주석).
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/qa/test_tools.py -q -k "find_people or baseline"` / Expected: FAIL
- [ ] **Step 3: 구현한다.** 줄이 넘치면 지금처럼 사람 줄(그 사람의 스레드 줄 포함)을 뒤에서부터 뺀다.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/qa -q` / Expected: PASS(예산이 빠듯한 `test_graph.py`·`test_runner.py`의 `input_chars`가 깨지면 시험 뜻을 지키며 값만 올린다)

### Task 7: `list_mails` 사람 인자의 완전한 주소 정확 일치

**Files:**
- Modify: `src/mailmgr/features/qa/domain/person_filter.py` (`PersonFilter.exact: bool`), `src/mailmgr/app/qa_read.py` (`_person_match`), `src/mailmgr/features/qa/tools.py` (`sender`·`recipient`·`to` 설명에 "완전한 주소면 그 주소만")
- Test: `tests/features/qa/test_read_port.py`, `tests/features/qa/test_person_filter.py`

**Interfaces:**
- Produces: `parse_person("Suyeon.Lee@X.example")` → `PersonFilter("suyeon.lee@x.example", me=False, negate=False, exact=True)`. 완전한 주소 = `^[^@\s]+@[^@\s]+\.[^@\s]+$`.

- [ ] **Step 1: 실패하는 시험을 쓴다**
  - `test_full_address_matches_only_that_address`: `sender="lee@x.example"`가 `suyeon.lee@x.example` 메일을 고르지 않는다. `sender="!lee@x.example"`는 그 주소만 뺀다.
  - `test_count_and_list_agree_for_each_filter`에 `to="partner@x"` 꼴 완전 주소 사례 하나 더.
  - 이름·주소 일부(`"이수연"`, `"suyeon"`)는 지금처럼 글자 포함.
- [ ] **Step 2: 실패를 확인한다** — Run: `uv run pytest tests/features/qa/test_read_port.py tests/features/qa/test_person_filter.py -q` / Expected: FAIL
- [ ] **Step 3: 구현한다.** `exact`면 `lower(COALESCE(address,''))=?`.
- [ ] **Step 4: 통과를 확인한다** — Run: `uv run pytest tests/features/qa -q` / Expected: PASS(스키마 해시는 Task 6과 함께 한 번 갱신)

### Task 8: 문서 동기화·평가 DB 탐침·전체 검증

**Files:**
- Modify: `docs/design-docs/address-book-design.md`(status·확정 설명·거리 상한), `docs/design-docs/agent-qa-design.md`(find_people 행·결과 모양), `docs/design-docs/data-model-design.md`(새 표 4종), `docs/design-docs/attachments-design.md`(해석 단계에 서명 정리), `docs/design-docs/initial-build-design.md`(빌드 단계 목록), `docs/design-docs/agent-qa-tools.md`(스크래치패드 `gen_tool_doc.py`로 다시 뽑기), `docs/ARCHITECTURE.md`, `overview/index.html`, 이 계획의 진행 기록, `docs/exec-plans/index.md`

- [ ] **Step 1:** 코드 → `docs/ARCHITECTURE.md` → `overview/index.html` 순서로 맞춘다.
- [ ] **Step 2: 평가 DB 사본 탐침.** `C:\Users\jinsu\mailmgr-eval\v1.2.0\data`를 스크래치패드로 복사하고, 사본에서 정규화(주소록 채우기) → `interpretation.signatures`(연결 `nvidia:9`, 시간대 무시하는 시험용 창) → `search.index`를 `JobRunner`로 돌린다. 원본 평가 폴더는 건드리지 않는다.
  - 확인: `contact`·`contact_signature`·`signature_fields` 줄 수(주소 103개 근처, 서명 해시 ≤183), 최민재의 칸에 "파워트레인시험팀"이 없음, `find_people("이수연 책임")` 첫째 이수연, `find_people("PE팀 팀장")`·`find_people("품질보증팀")` 결과, `"xyz"` → 맞는 사람 없음. 거리 상한을 여기서 정해 설계 문서에 적는다.
- [ ] **Step 3: 사람·부서·직함 문항 탐침.** `qa-probe/`에 사람 찾기 문항 8개(이름·부서·직함·기관·동명이인 박지훈)를 만들어 사본으로 `qa eval`을 돌리고 `find_people`·`list_mails` 호출을 본다(점수는 보지 않는다).
- [ ] **Step 4: 전체 검증.** Run: `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`, `graphify update .`, 프록시 키 앞부분으로 `git diff` 검사(0건) / Expected: 모두 통과, 마지막 값 0.
- [ ] **Step 5:** 사용자에게 결과를 보고하고 커밋 여부를 묻는다.

## 진행 기록

- 2026-11-28: Task 1~7 구현(주소록 표·서명 칸 나누기 해석 단계·주소록 색인·`contacts`/`contact` 읽기 포트·`find_people` 새 출력·`list_mails` 완전한 주소 정확 일치).
- 2026-11-28 Task 8: 문서 동기화. 평가 DB 사본 탐침 결과 주소 102개, 자기 서명 184줄(해시 183개), 서명 칸 LLM 183개 모두 성공(nemotron, 93.5초), 주소록 색인 100개(받기만 한 주소 중 대상 메일 밖 2개 제외). 최민재 칸에 "파워트레인시험팀" 없음.
  - `find_people("이수연 책임")` 첫째 이수연 팀장, "품질보증팀" 품질보증팀 4명이 위, "xyz" 맞는 사람 없음.
  - 거리 상한 0.5 → 0.75(0.5면 벡터 후보가 거의 다 버려짐). RRF 동점은 키워드 순위로, 부서로 끝나는 표시 이름("PE팀 전체")은 정확한 이름 일치에서 뺐다.
- 2026-11-28 커밋 `fbdc422` 뒤: 사람 문항 탐침 PP-04(생산기술팀 박지훈)가 서명 없는 동명이인을 못 가려 실패 → 서명에 없는 칸을 표시 이름에서 채움(`contact_fields`). 다시 돌린 PP-04는 `find_people` → `list_mails sender=jihoon.park2@…`로 답함.
- 2026-11-28: 바뀐 칸 표시(사용자 결정 B안). 칸마다 바로 앞 값을 "(이전 ○○)"로 보이고 예전 값을 키워드 색인에 넣음. 평가 DB 사본에서 바뀐 것으로 잡힌 사람은 실제 승진 5명(김도윤·소은영·곽민지·최아름·임세빈)뿐이고 번갈아 쓴 서명(Lukas Brenner·박지훈 영문 서명)·표기 차이는 잡히지 않음. 팀 이름 변경 추론은 보류.
