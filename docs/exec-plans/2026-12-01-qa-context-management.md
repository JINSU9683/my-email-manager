---
type: ExecPlan
title: 질문 탭 문맥 관리 구현
description: chat.db·eval.db 분리, 시도별 사용량과 문맥 측정, 대화 문맥 이어 쓰기, 토큰 기준 자동·수동 압축, 문맥 표시 화면, 문서·측정의 작업별 계획
status: active
last_updated: 2026-12-01
---

# 질문 탭 문맥 관리 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 질문 대화가 Claude Code처럼 도구 결과까지 이어지는 문맥으로 동작하고, 토큰 기준 자동·수동 압축과 문맥 표시를 갖추며, 사용자 대화는 `chat.db`, 평가 결과는 `eval.db`에 둔다.

**Architecture:** 공용 `Store`가 파일 이름을 받아 `chat.db`·`eval.db`를 연다. 질문 기능은 대화·턴·출처·메시지·장부·압축 기록을 `chat.db`에 두고, 완전 삭제는 `mail.db` 이벤트 아웃박스 구독으로 따라간다. 메인 호출마다 시도별 사용량을 모아 문맥을 재고, 다음 호출 전 추정값이 압축 한계를 넘으면 `qa_compact`로 대화 전체를 요약해 이어 간다.

**Tech Stack:** Python 3.12, SQLite(WAL), LangGraph·LangChain 메시지, FastAPI, React 19, Playwright

**Spec:** [질문 탭 문맥 관리](../design-docs/qa-context-management-design.md), [ADR-0015](../design-docs/adr/0015-chat-transcript-store.md). 앞 맥락: [채팅 UI 개편](../design-docs/qa-chat-ui-design.md), [질문 탭 설계](../design-docs/agent-qa-design.md).

## Global Constraints

- 자동 시험은 로컬 모델·가짜 LLM만 쓴다. 외부 API·`codex exec`는 수동 연결 시험 전용이다.
- 압축 한계 = `qa_main num_ctx − qa_main 출력 최대 토큰`, 설정 `auto_compact_pct`(1~100, 기본 100)를 곱한다. `auto_compact` 기본 켬.
- 한 메인 호출 앞에서 압축은 최대 5번. 그래도 넘치면 기존 축소(`trim_messages`·검색 요약 바꾸기), 그래도 넘치면 턴 오류 `context_full`.
- 요약 분량 상한은 `qa_compact` 단계의 출력 최대 토큰뿐이다. 근거·항목 개수 제한, 압축 뒤 근거 다시 넣기는 없다.
- 추정 비율 기본값 0.5토큰/글자. 측정이 있으면 `입력 토큰 ÷ 보낸 글자 수`.
- 경고: 자동 압축까지 20% 이하 문구, 5% 이하 강조. 수동 압축 최소 추정 2,000토큰, 지시문 500자.
- 이미지 블록은 저장 때 `[이미지 근거 N · 설명]` 글로.
- 사용자 프로필은 메인 시스템 프롬프트 추가분에만. 날짜는 `오늘: YYYY-MM-DD`(시각 없음)를 첫 질문, 압축 뒤 머리, 마지막으로 넣은 날짜와 오늘이 다른 질문에만(마지막 날짜는 대화에 저장).
- 스킬 본문은 메시지에 두고, 요약 입력에서는 `[고정 정보: 스킬 {이름} — 압축 뒤 다시 넣음]`, 압축 뒤 스킬당 5,000토큰·합계 25,000토큰까지 최근 것부터 다시 넣음, 요약 속 같은 줄 삭제.
- 입력 한도(메인·`qa_semantic_search`·`qa_explore`)는 토큰 추정 기준. `TOKENS_PER_CHAR = 1.5`는 `_shrunk`와 비율을 모르는 첫 호출의 안전 한도에만.
- 근거 확인을 통과하지 못한 문장은 빼지 않고 `근거 확인 안 됨`으로 표시, 출처 번호 없음, 복사에서 제외.
- 동시 실행: 질문 LLM 단계가 모두 원격이면 동시에, 하나라도 로컬이면 혼자. 대화당 1개, `qa.max_concurrent` 기본 3(1~8), 넘으면 `대기 중`.
- 화면 글(그대로): `문맥 37%`, `약`, `· 자동 압축까지 12%`, `· 자동 압축 꺼짐`, `대화를 압축함 · 자동|수동 · 약 52,300 → 6,100토큰`, `대화 압축 중 · N초`, `입력 8,120 · 출력 640`, 도구 메시지 `실행이 중지되어 결과 없음`, `[제외된 메일의 내용이라 생략]`, 오류 `문맥이 가득 차 더 진행할 수 없습니다. 새 대화를 시작하세요.`
- `mail.db`에는 메일과 그 처리(수집·해석·색인·작업·사건·LLM 실행 기록)만 남긴다.
- 매 작업 끝: `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, 화면을 고친 작업은 `cd web && npm run lint && npm run typecheck && npm run build`. 코드 변경 뒤 `graphify update .`.

## Review Focus

- 완전 삭제 커밋 직후 서버가 죽어도 다음 시작 때 대화가 지워져야 한다 → Task 1 시험.
- 옮기기가 중간에 끊긴 뒤 다시 켜면 데이터가 두 번 들어가거나 사라지면 안 된다 → Task 1 시험.
- 병렬 서브 에이전트의 토큰이 섞이면 안 된다 → Task 2 시험.
- 중지된 턴의 짝 없는 도구 호출 때문에 다음 턴 공급사 호출이 거부되면 안 된다 → Task 3 시험.
- 제외한 메일 내용이 다음 턴 입력에 들어가면 안 된다 → Task 3 시험.
- 한 도구 결과가 한계보다 커도 압축이 끝없이 돌면 안 된다 → Task 4 시험.

---

### Task 1: chat.db·eval.db 분리

**Files:** `src/mailmgr/core/store/db.py`, `src/mailmgr/app/assembly.py`, `src/mailmgr/features/qa/schema.py`·`store.py`·`runner.py`, `src/mailmgr/app/qa.py`·`qa_api.py`, `src/mailmgr/features/search/schema.py`·`evaluation.py`, `src/mailmgr/features/qa/evaluation.py`, `src/mailmgr/app/search_runtime.py`, `src/mailmgr/app/reset.py`·`reset_relink.py`, `docs/SECURITY.md`, 시험 `tests/core/`, `tests/features/qa/test_store.py`, 새 `tests/features/qa/test_chat_db.py`, reset 시험

**Interfaces:**
- Produces: `Store(data_dir, *, db_file: str = "mail.db", config=..., background=False)`. `blobs`는 `mail.db` 저장소에서만 쓴다(다른 파일이면 만들지 않아도 된다). `assembly.open_chat_store(data_dir, config_dir=None) -> Store`, `assembly.open_eval_store(data_dir, config_dir=None) -> Store`(각자 마이그레이션 후 반환).
- `qa.schema.CHAT_MIGRATIONS`(qa 표 전체를 새 기준으로, `qa_turn.error`에 `context_full` 허용, `context_tokens`·`context_limit` NULL 허용 열 포함), 평가 표 마이그레이션 `EVAL_MIGRATIONS`.
- `qa.store.sync_purges(chat_conn, mail_conn) -> int`: 커서(`chat.db`의 표) 다음 `mail.purged` 사건을 지금 두 트리거와 같은 규칙으로 반영하고 커서를 같은 트랜잭션으로 올린다. 처리 건수를 돌려준다.
- `qa.store.move_from_mail_db(chat_store, eval_store, mail_store) -> bool`: 설계의 처음 켤 때 옮기기.
- `finish_turn`의 메일 존재 확인은 인자로 받은 `mail_exists: Callable[[int], bool]`로 바꾼다.
- 호출 위치: 완전 삭제 커밋 직후(같은 프로세스), 서버 시작, 턴 시작 전 `sync_purges`.

- [x] **Step 1: 실패하는 시험**
  - `test_chat_db.py::test_move_copies_rows_once_and_drops_mail_tables_and_triggers`: 질문·평가 표에 행이 있는 `mail.db` → 옮긴 뒤 `chat.db`·`eval.db` 행 수가 같고 `mail.db`에 `qa_%`·`search_eval_%` 표와 트리거 두 개가 없음. 다시 불러도 행 수 그대로.
  - `test_chat_db.py::test_move_interrupted_then_retried_is_complete`: 복사 도중 예외를 넣은 뒤 다시 실행 → 행 수 일치, 중복 없음, `mail.db` 원본은 완료 전까지 남아 있음.
  - `test_chat_db.py::test_purge_event_deletes_conversation_after_restart`: 메일 완전 삭제 사건을 커밋하고 `sync_purges`를 부르기 전에 저장소를 닫음 → 다시 열고 `sync_purges` 뒤 그 메일을 쓴 대화 없음, 다른 대화는 남음, 두 번째 호출은 0.
  - `test_chat_db.py::test_restored_replaced_relinks_instead_of_deleting`: `reason=restored_replaced, by=새번호` → 대화 남고 출처·턴 메일 번호가 새 번호.
  - 기존 `test_store.py`·reset 시험을 `chat.db`·`eval.db` 기준으로 고친다(동작 기대값은 그대로).
- [x] **Step 2:** 해당 시험 FAIL 확인
- [x] **Step 3:** 구현. 화면·CLI·평가가 모두 새 저장소를 쓰게 잇고, `docs/SECURITY.md`의 "질문 대화에 메일 내용이 오래 남음" 행을 설계 [보안](../design-docs/qa-context-management-design.md#보안)대로 고친다.
- [x] **Step 4:** 전체 시험·lint·type PASS
- [x] **Step 5:** 커밋 `feat: 질문 대화는 chat.db, 평가 결과는 eval.db로 분리`

### Task 2: 시도별 사용량, 문맥 측정, 서브 에이전트 토큰

**Files:** `src/mailmgr/features/qa/ports.py`, `src/mailmgr/app/qa_llm.py`, `src/mailmgr/features/qa/graph.py`, `src/mailmgr/features/qa/runner.py`, `src/mailmgr/features/qa/store.py`, `tests/features/qa/fakes.py`, 시험 `tests/test_qa_llm.py`, `tests/features/qa/test_events.py`, `test_parallel_tools.py`, `test_runner.py`, `test_store.py`

**Interfaces:**
- Consumes: Task 1 `chat.db` 턴 열 `context_tokens`·`context_limit`.
- Produces:
  - `ports.AttemptUsage(tokens: TokenUsage, context_limit: int)`, `ports.usage_sink: ContextVar[list[AttemptUsage] | None]`. `QaLlm._count`가 실행 기록 행마다 넣는다(`params` JSON의 `num_ctx`). `add_usage`(작업자→메인 전달)는 넣지 않는다.
  - `ports.MainContext(tokens: int, limit: int, sent_chars: int)` + `as_dict()`.
  - `ObservedLlm.call`이 호출마다 수집함을 열고 닫는다. `qa_main`이면 마지막 시도 중 입력 > 0인 값과 보낸 글자 수(시스템·도구 설명 포함)로 `MainContext`를 만든다. 사건 `{"type":"context","tokens","limit","threshold","estimated":false}`를 `model_end` 바로 뒤에 내고 `observe_context`를 부른다.
  - graph.py `tool_call_id: ContextVar[str|None]`(순차 도구 실행·`force_search` 동안). 귀속 키 = `tool_call_id` 또는 `batch_call_id`. `SUBAGENT_TOOLS`의 `tool_end`에 합이 0이 아니면 `"tokens": {"input","cached_input","output"}`.
  - `build_graph(..., observe_context: Callable[[MainContext], None] = ...)`, `run(...)` 같은 이름 인자.
  - `store.save_context(conn, turn_id, ctx: MainContext) -> bool`. `get_turn()["context"]` = `{"tokens","limit"}` 또는 `None`. `retry_turn`이 비운다. 러너 `status()`가 실행 중 값을 싣는다.
  - `FakeLlm(..., context_limit=0)`: 0보다 크면 호출마다 `AttemptUsage(per_call, context_limit)`를 수집함에 넣는다.

- [x] **Step 1: 실패하는 시험**
  - `test_qa_llm.py::test_count_reports_each_attempt_with_num_ctx_to_open_sink`: 두 시도(입력 100·120, 출력 5·7, num_ctx 8192) → 수집함에 두 `AttemptUsage`, 수집함이 없으면 아무 일 없음.
  - `test_events.py::test_main_context_event_uses_last_attempt_and_reports_limit`: `per_call=TokenUsage(500,0,20), context_limit=8192`, 메인 2회 → `context` 사건 2개(`tokens 500, limit 8192`), 각각 `qa_main`의 `model_end` 바로 뒤.
  - `test_events.py::test_context_is_last_attempt_not_sum`: 한 호출에 시도 입력 300·450 → `tokens == 450`.
  - `test_events.py::test_failed_main_call_still_reports_context`.
  - `test_events.py::test_subagent_tool_end_carries_its_tokens_only`: `semantic_search` 안 2회(`TokenUsage(30,10,4)`) → `tool_end.tokens == {"input":60,"cached_input":20,"output":8}`, 서브 에이전트가 아닌 도구에는 `tokens` 없음, 메인 토큰은 어느 도구에도 없음.
  - `test_parallel_tools.py::test_parallel_subagents_keep_tokens_apart`: 동시 2개, 작업자 `per_call` 10·200 → 각자 호출 수 × 10, × 200.
  - `test_store.py::test_context_saved_read_and_cleared_on_retry`, `test_runner.py::test_finished_turn_keeps_last_main_context`(관찰 100 → 900, 저장값 900, 실행 중 `status()`에도 900).
- [x] **Step 2:** FAIL 확인
- [x] **Step 3:** 구현
- [x] **Step 4:** 시험 PASS
- [x] **Step 5:** 커밋 `feat: 메인 문맥 측정과 서브 에이전트 도구별 토큰`

### Task 3: 대화 문맥 이어 쓰기

**Files:** `src/mailmgr/features/qa/` 새 모듈 `transcript.py`(메시지 저장·불러오기·정리), `domain/ledger.py`(직렬화), `graph.py`(`prepare`·`response`·턴 끝), `runner.py`, `store.py`, `schema.py`(chat 마이그레이션 추가), `evaluation.py`(이어 묻기), 시험 새 `tests/features/qa/test_transcript.py`, `test_evaluation.py`

**Interfaces:**
- Consumes: Task 1 chat 저장소, Task 2 `MainContext`.
- Produces:
  - `Ledger.dump() -> dict`, `Ledger.load(data, *, start_number: int = 1) -> Ledger`(번호 이어 쓰기). 항목별 등록 턴 번호를 보존.
  - `transcript.Transcript`: `load(conn, conversation_id) -> list[BaseMessage]`(짝 없는 도구 호출에 `실행이 중지되어 결과 없음` 채움), `append(conn, conversation_id, turn_id, messages, mail_ids)`, `drop_turn(conn, turn_id)`(다시 시도), `replace_with_summary(conn, conversation_id, summary_message, keep_from_turn: int|None)`.
  - 메시지마다 보인 메일 번호(도구 호출 동안 `observed_mails` 차이 + 등록 근거의 메일).
  - `run(question, history, ..., transcript: Sequence[BaseMessage] | None, ledger_state: dict | None, on_messages: Callable[[list[BaseMessage], list[list[int]]], None])`: 메시지는 생기는 대로 `on_messages`로 넘기고 러너가 바로 저장한다.
  - 받아들여진 `submit_answer`에 짝 도구 메시지: `답변을 제출했습니다. 사용자에게 보인 답변:` + 확정 답변(`[n]`) + 뺀 문장 수·확인하지 못한 것.
  - 읽기 경계 밖 메일의 메시지는 보낼 사본에서 `[제외된 메일의 내용이라 생략]`, 그 장부 항목은 이번 턴 근거 확인에서 제외.
  - 옛 대화 시작: 저장 메시지가 없고 이전 턴이 있으면 첫 메시지를 `summary` + `history_text`의 "이전 대화(도구 기록 없음)"로. 새 장부 번호는 그 대화 출처의 최대 번호 + 1부터.
  - `qa eval --followups`가 같은 이어 쓰기를 메모리 안 저장소로 쓴다.
  - 고정 정보: 프로필을 `prepare`의 사용자 메시지에서 빼 시스템 추가분으로. 첫 질문 메시지는 `오늘: YYYY-MM-DD` + `새 질문: …`, 다음 질문은 `새 질문: …`만. 대화별 읽은 스킬(이름·내용 해시·순서) 저장.
  - 모델 바꾸기: 메시지마다 만든 연결 종류·도구 호출 방식을 저장하고, 보낼 때 지금과 다르면 공급사 고유 값을 빼고 지금 방식(표준 ↔ JSON)으로 바꾼다.
  - 답변 표시 저장: 근거 확인을 통과하지 못한 문장을 답변 순서(위치)와 함께 턴에 저장하고 턴 응답에 싣는다(`answer_units: [{text, verified, citations}]` 형태, 이름은 빌더 몫). 짝 도구 메시지에 `(근거 확인 안 됨)` 표시. `SECURITY.md` 프롬프트 인젝션 행을 설계 [보안](../design-docs/qa-context-management-design.md#보안)대로.

- [x] **Step 1: 실패하는 시험**(`test_transcript.py`)
  - `test_second_turn_sees_first_turn_tool_results`: 1턴 `semantic_search` 결과 메시지가 2턴 첫 `qa_main` 호출 입력에 있음.
  - `test_second_turn_can_cite_first_turn_evidence`: 2턴 답이 1턴 근거 [2]를 인용 → 근거 확인 통과, 출처에 그 근거.
  - `test_transcript_survives_runner_restart`: 러너를 새로 만들어도 위 두 가지 동일.
  - `test_stopped_turn_dangling_tool_call_gets_placeholder`: 도구 실행 중 중지 → 다음 턴 입력에 짝 도구 메시지 `실행이 중지되어 결과 없음`.
  - `test_retry_drops_turn_messages_and_ledger_entries`.
  - `test_excluded_mail_content_not_sent`: 1턴에서 읽은 메일을 제외 → 2턴 입력에 그 글이 없고 `[제외된 메일의 내용이라 생략]`, 그 근거를 인용하면 근거 확인에서 빠짐.
  - `test_submit_answer_pair_carries_verified_answer`: 근거 확인이 한 문장을 뺀 경우 짝 도구 메시지에 확정 답변과 `뺀 문장 1개`.
  - `test_legacy_conversation_bootstraps_from_history_and_continues_numbers`.
  - `test_image_blocks_stored_as_text_marker`.
  - `test_evaluation.py::test_followups_use_transcript`.
  - `test_profile_in_system_prompt_only`: 프로필 줄이 메인 시스템 메시지에 있고 사용자 메시지·저장 메시지에 없음.
  - `test_date_only_on_first_question_without_time`: 1턴 메시지에 `오늘: 2026-12-01`(시각 없음), 같은 날 2턴 메시지에 날짜 없음, `now`를 다음 날로 바꾼 3턴 메시지에 `오늘: 2026-12-02`, 같은 날 4턴에는 없음.
  - `test_switching_tool_mode_rewrites_sent_copy`: 1턴 표준 도구 호출(생각 서명 포함) → 2턴 JSON 방식 연결에서 보낸 사본에 고유 값 없음·JSON 글 형식, 저장 원본은 그대로.
  - `test_unverified_sentences_kept_in_order_and_marked`: 근거 확인이 2번째 문장을 통과시키지 않음 → 턴 응답 단위 순서 유지, 그 단위 `verified=false`·인용 없음, 짝 도구 메시지에 `(근거 확인 안 됨)`.
- [x] **Step 2:** FAIL 확인
- [x] **Step 3:** 구현. 기존 `plan_compaction` 경로는 Task 4에서 바꾸므로 이 작업에서는 옛 대화 시작에만 `history_text`를 쓴다.
- [x] **Step 4:** PASS(기존 `tests/features/qa` 전체 포함)
- [x] **Step 5:** 커밋 `feat: 질문 대화 문맥을 도구 결과까지 이어 쓴다`

### Task 4: 문맥 추정과 자동·수동 압축

**Files:** `src/mailmgr/features/qa/compact.py`(재작성), `domain/context.py`(`plan_compaction` 제거), `graph.py`, `runner.py`, `settings.py`(설정 `auto_compact`·`auto_compact_pct`), `store.py`·`schema.py`(압축 기록 표), 요약 프롬프트 파일(기존 `qa_compact` 프롬프트를 설계 기준으로 고침), `src/mailmgr/app/qa_api.py`(context·compact API, 설정 API), 시험 `tests/features/qa/test_compact.py`, `test_qa_api.py`

**Interfaces:**
- Consumes: Task 3 `Transcript`, Task 2 `MainContext`.
- Produces:
  - `compact.estimate(measured: MainContext | None, added_chars: int, ratio: float | None) -> int`, `compact.threshold(num_ctx, max_tokens, pct) -> int`.
  - `compact.summarize(messages, *, llm, budget, check_cancel, instructions: str = "") -> str`(나눠 보내며 누적).
  - 그래프: 메인 호출 직전 추정 ≥ 한계면 압축(최대 5회), 공급사 문맥 초과 오류면 1회 압축 후 재호출, 요약 실패면 안내 `compact_failed`로 축소 진행. 사건 `compact_start`·`compact_end`(`trigger`, `before`, `after`, `status`)와 추정 `context` 사건(`estimated: true`).
  - 압축 기록: 대화, 이어지는 첫 턴, 종류, 지시문, 요약, 전·후 추정 토큰, 시각. 압축 전 메시지는 지운다.
  - API: `GET /api/qa/conversations/{id}/context` → `{tokens, estimated, limit, threshold, auto_compact, auto_compact_pct, breakdown: [{key, tokens}], last_compaction}`(`key`: `system`·`tools`·`summary`·`messages`·`tool_results`·`reserve`·`free`), `POST /api/qa/conversations/{id}/compact {instructions?}` → 202(실행 중 409, 추정 2,000 미만이면 400 `too_small`), 대화 응답에 `compactions`.
- [x] **Step 1: 실패하는 시험**(`test_compact.py`)
  - `test_estimate_and_threshold_values`: 측정 10,000 + 2,000자 × 0.5 = 11,000, 측정 없음 → 비율 0.5. `threshold(65536, 8192, 100) == 57344`, `pct 50 → 28672`.
  - `test_auto_compact_before_main_call_when_over_threshold`: 압축 뒤 문맥이 요약 메시지로 시작, `chat.db`에 압축 전 메시지 없음, 압축 기록 1개, 같은 턴이 답을 냄.
  - `test_mid_turn_compaction_repeats_question`.
  - `test_compaction_capped_at_five_then_context_full`: 매번 한계보다 큰 도구 결과 → 압축 5회 뒤 축소, 그래도 넘치면 오류 `context_full`.
  - `test_provider_overflow_triggers_one_compaction_and_retry`.
  - `test_summary_failure_falls_back_with_notice`.
  - `test_auto_compact_off_never_compacts`.
  - `test_summary_bounded_by_compact_max_tokens`: 가짜 요약 응답이 상한을 넘으면 게이트웨이 상한이 적용되는 것을 단계 설정으로 확인(분량 자르기를 코드에 따로 두지 않는다).
  - `test_qa_api.py::test_context_endpoint_breakdown_sums_to_measured`, `test_manual_compact_conflict_and_too_small`, `test_manual_compact_passes_instructions`.
  - `test_skill_body_once_after_two_compactions`: 스킬을 읽은 대화를 두 번 압축 → 보낸 사본에 스킬 본문 정확히 1번, 요약 입력에는 표지, 요약에 본문과 같은 줄이 있으면 지워짐.
  - `test_skill_reinject_limits`: 스킬 3개(각 추정 6,000·3,000·3,000토큰) → 5,000 넘는 것은 이름만, 합계 25,000 안에서 최근 것부터.
  - `test_trim_not_before_auto_compact`: `num_ctx 65536, max_tokens 8192`, 비율 0.5에서 글자 40,000자 문맥 → 생략 없음. 압축 5회 뒤에도 넘칠 때만 생략.
  - 서브 에이전트 입력 한도가 토큰 추정 기준인지 `test_semantic_search.py`·`test_explore.py`에 한 개씩.
- [x] **Step 2:** FAIL 확인
- [x] **Step 3:** 구현
- [x] **Step 4:** PASS
- [x] **Step 5:** 커밋 `feat: 토큰 기준 자동·수동 압축과 문맥 내역 API`

(Task 4 Files에 더함: `src/mailmgr/core/llm/gateway.py`(`input_chars`·`input_limit`이 측정 비율을 받을 수 있게), `src/mailmgr/app/qa_llm.py`, `src/mailmgr/features/qa/skills.py`, `semantic_search`·`explore` 서브 에이전트의 입력 예산 계산.)

### Task 4b: Claude Code 방식 압축(메인 모델 요약 + 글 방식 대비책)

2026-12-01 사용자 결정: 압축 요약을 Claude Code처럼 같은 모델에 지금 대화를 그대로 보내 받는다. 설계 [자동 압축 › 방법](../design-docs/qa-context-management-design.md#자동-압축).

**Files:** `src/mailmgr/features/qa/compact.py`(`NativeStyle`·`NativeRequest`·`CompactResult`, `summarize_native`), `graph.py`(`compress`가 직전 메인 호출과 같은 앞부분으로 A 요청, `ObservedLlm`이 요약 호출을 메인 호출·측정에서 뺌), `runner.py`(수동 압축 같은 경로, 설정 폴더 프롬프트·`qa_compact` 출력 상한), `ports.py`·`app/qa_llm.py`(`call(max_tokens=)`), `core/llm/gateway.py`(`free_text`: 도구 정의는 보내되 응답은 글로 받기), `schema.py`(chat.db 마이그레이션 4: `qa_compaction.method`·`reason`), `store.py`, 새 프롬프트 `src/mailmgr/prompts/qa_main.compact.md`, 시험 `tests/features/qa/test_compact.py`, `test_qa_api.py`, `test_cli_qa.py`

**Interfaces:**
- A: `qa_main` 단계에 직전 메인 호출과 같은 시스템·도구 정의·메시지 사본 + 요약 지시 하나. 출력 상한은 이 호출에만 `qa_compact` 값. 도구 호출·빈 글이면 교정 문구를 붙여 한 번 더, 또 그러면 B.
- 판단: (추정 + 요약 지시 + 요약 출력 상한) ≤ `num_ctx − CONTEXT_MARGIN_TOKENS`이면 A, 아니면 B(`too_large`). 길이 초과 거절은 B(`overflow`), 그 밖의 호출 오류는 B(`error`).
- B: 지금의 글 방식(`qa_compact`로 나눠 요약).
- 압축 기록에 `method`(`native`|`text`)·`reason`, `compact_end` 사건에 `method`. 화면은 바꾸지 않는다.
- [x] **Step 1: 실패하는 시험**: `test_native_compaction_reuses_main_prefix`, `test_native_compaction_tool_call_retries_then_falls_back`, `test_native_compaction_too_large_uses_text`, `test_native_compaction_overflow_falls_back`, `test_native_summary_strips_skill_lines`. 기존 시험은 방식에 맞게 기대값만 고친다(5회 상한·`context_full`·스킬 1회·수동 지시문 규칙 유지).
- [x] **Step 2:** FAIL 확인
- [x] **Step 3:** 구현
- [x] **Step 4:** PASS, `uv run pytest`·ruff·lint-imports·mypy
- [x] **Step 5:** 커밋 `feat: 대화 압축을 메인 모델 요약으로, 글 방식은 대비책으로`

### Task 5: 원격 실행 동시 실행

**Files:** `src/mailmgr/features/qa/runner.py`, `src/mailmgr/features/qa/settings.py`, `src/mailmgr/app/qa.py`·`qa_api.py`, 시험 `tests/features/qa/test_runner.py`, `tests/test_qa_api.py`

**Interfaces:**
- Consumes: Task 1~4의 러너·저장소.
- Produces: 러너의 실행 자리 하나(`_active`)를 실행 집합으로 바꾼다. `is_remote_only(config) -> bool`(설계의 7개 단계가 모두 로컬 Ollama가 아님, 판정은 `qa_llm`의 로컬 판정과 같은 규칙). 원격 전용 실행은 `qa.max_concurrent`까지 함께, 로컬 포함 실행은 다른 실행이 없을 때만. 대화당 하나. 넘치면 대기열(턴 상태 `running`, 단계 `queued`, 화면 `대기 중`). 중지는 대기열에서도 된다. 평가 자리 잡기·GPU 임대는 로컬 실행에만.
- [x] **Step 1: 실패하는 시험**
  - `test_two_remote_conversations_run_concurrently`: 가짜 실행 두 개가 서로를 기다리는 장벽을 통과(동시에 돌지 않으면 시간 초과).
  - `test_local_stage_runs_exclusively`: 한 단계를 로컬로 바꾼 설정 → 두 번째 실행은 첫 실행이 끝난 뒤 시작.
  - `test_same_conversation_second_turn_conflicts`: 409.
  - `test_over_limit_queues_and_runs_later`: `max_concurrent=1` → 두 번째 `queued`, 첫 실행 끝나면 실행, 대기 중 중지하면 `stopped`.
  - `test_status_and_stop_address_each_execution`: 동시 실행 둘의 `status()`·`stop()`이 서로 섞이지 않음.
- [x] **Step 2:** FAIL 확인
- [x] **Step 3:** 구현(설정 API에 `max_concurrent`)
- [x] **Step 4:** 전체 시험 PASS(`timing` 표시 시험 포함 `uv run pytest -m timing -n 0`)
- [x] **Step 5:** 커밋 `feat: 원격 연결 질문 실행의 동시 실행`

### Task 6: 화면

**Files:** `web/src/ask.tsx`, `web/src/qa-process.tsx`, 새 `web/src/qa-context.tsx`(채팅 바 표시·내역·압축 대화상자), 에이전트 설정 화면(실행 한도 근처), `web/src/ask.css`, 시험 `tests/features/qa/test_browser.py`

**Interfaces:**
- Consumes: 사건 `context`·`compact_start`·`compact_end`·`tool_end.tokens`, 턴 `context`, 대화 `compactions`, Task 4 API.
- Produces: 설계 [화면](../design-docs/qa-context-management-design.md#화면)·[모델 글과 답변 표시](../design-docs/qa-context-management-design.md#모델-글과-답변-표시)와 Global Constraints의 글. 누적 토큰 줄(`tokenText`·`TokenLine`·과정 머리 줄) 제거. 턴 과정을 접지 않고 대화 흐름에 펼침(생각만 `생각 · N초` 한 줄 접기), 최종 답변 카드(`최종 답변`), 통과 못한 문장은 흐린 글자 + `근거 확인 안 됨`, 복사는 통과 문장만, `대기 중` 표시, 설정의 동시 실행 수.

- [x] **Step 1: 브라우저 시험 고치기(실패 확인)**: 가짜 실행에 `context`·압축·`tool_end.tokens` 사건과 API 응답을 넣고
  - 채팅 바 `문맥 37%`, 추정이면 `약`, 20% 이하 `· 자동 압축까지 12%`, 5% 이하 강조 클래스, 꺼짐 `· 자동 압축 꺼짐`, 새 대화에서 숨김, 새로 고침 뒤 유지
  - 내역 열기: 항목 7개와 합
  - [압축] → 지시문 → 요청 본문에 지시문, 진행 `대화 압축 중`, 끝나면 `대화를 압축함 · 수동 · 약 …` 펼치면 요약
  - 도구 행 `입력 8,120 · 출력 640`
  - `.qa-tokens`·과정 머리 토큰 줄 없음
  - 설정 자동 압축 켬/끔·%·동시 실행 수 저장 후 새로 고침 유지
  - 끝난 턴에서 메인 글·초안·되돌림이 펼쳐져 보임(기존 "끝난 턴 접힘" 시험 기대값을 바꾼다), 생각은 접힌 한 줄
  - 최종 답변 카드에 통과 못한 문장이 `근거 확인 안 됨`과 함께 제자리에, 출처 칩 없음, 복사 결과에 없음, 새로 고침 뒤 같음
  - 대기열 턴에 `대기 중`
- [x] **Step 2:** `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 uv run pytest -m "slow or not slow" tests/features/qa/test_browser.py -n 0` FAIL
- [x] **Step 3:** 구현
- [x] **Step 4:** 같은 명령 PASS, `npm run lint`·`npm run typecheck` PASS
- [x] **Step 5:** 커밋 `feat: 문맥 표시·내역·수동 압축 화면`

### Task 7: 문서 동기화와 측정

**Files:** `docs/ARCHITECTURE.md`, `docs/CHANGELOG.md`, `overview/index.html`, `docs/design-docs/agent-qa-design.md`(대화 저장·이어 묻기 절이 새 설계를 가리키게), `docs/design-docs/data-model-design.md`(파일 3개), `docs/exec-plans/index.md`, 이 계획(완료 표시)

- [ ] **Step 1:** 문서 갱신(코드 확인 → ARCHITECTURE → overview 순서)
- [ ] **Step 2:** 병합 전 시험: `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, 브라우저 시험, 실제 로컬 LLM 시험 `MAILMGR_TEST_LLM=1`(가능하면)
- [ ] **Step 3: 측정**: 측정 저장소 `C:\Users\jinsu\mailmgr-eval\v1.2.0`의 **사본**에서 기준선 v1.2.0-bl1130과 같은 문항·설정(이어 묻기 포함)으로 `qa eval`을 돌리고, `qa track --base 기준 --new 새`로 얻음·잃음, 이어 묻기 정답률, 턴당 입력 토큰을 표로 이 계획 끝에 붙인다. 한 턴 문항이 흔들림 밖으로 떨어지면 원인 메모와 함께 멈추고 조정자에게 알린다. 외부 채점이 필요한 문항은 조정자에게 묻고 진행한다.
- [ ] **Step 4:** `graphify update .`, 커밋 `docs: 질문 탭 문맥 관리 반영과 측정`
