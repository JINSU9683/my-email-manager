---
type: ExecPlan
title: 질문 탭 문맥 관리 구현
description: chat.db·eval.db 분리, 시도별 사용량과 문맥 측정, 대화 문맥 이어 쓰기, 토큰 기준 자동·수동 압축, 문맥 표시 화면, 문서·측정의 작업별 계획
status: completed
last_updated: 2026-12-02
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

### Task 4c: 압축 실험과 요약 지시 최적화

2026-12-01 조정자 지시: 실제 상황을 흉내 낸 여러 대화로 압축을 돌려 보고 A 요약 지시(`qa_main.compact.md`)를 고친다. 모델 조건은 원격만(사용자 결정).

**Files:** `src/mailmgr/features/qa/compact_bench.py`(새), `app/cli.py`(`qa bench-compact`), `evaluation.py`(`load_qa_payload`, `answer_question`의 `after_turn`), `transcript.py`(`EvaluationHistory` 한도 덮어쓰기·압축 기록), `runner.py`(`compact_prompt`·`compact_once`), `compact.py`·`graph.py`·`schema.py`(마이그레이션 5)·`store.py`(A 출력 상한 수정, 아래), 시험 `tests/test_qa_bench_compact_cli.py`·`tests/features/qa/test_compact.py`, 예시 `tests/fixtures/compact_scenarios.json`

- [x] **Step 1:** 실험 명령 `qa bench-compact`(시나리오 파일, `--prompt`로 요약 지시 바꿔 끼우기, `--no-compact`, `--repeat`·`--resume`·`--rejudge`·`--endpoints`). 행마다 압축 횟수·방식·대비책 이유·요약 글·요약 토큰·시간·캐시 읽기, 탐침 채점, must_keep·must_not, 장부 밖 [n], 스킬 본문 중복, 수동 지시 반영을 남긴다. 가짜 모델 시험. 커밋 `feat: 압축 시나리오 실험 명령(qa bench-compact)`
- [x] **Step 2:** 시나리오 16개(아래 표), 측정 폴더 `C:\Users\jinsu\mailmgr-eval\compact-exp\qa\compact_scenarios.json`(만드는 스크립트 `make_scenarios.py`)
- [x] **Step 3:** 측정(사본 `compact-exp`), 아래 결과
- [x] **Step 4:** 채택한 v2를 `src/mailmgr/prompts/qa_main.compact.md`에 반영, 커밋 `feat: 압축 요약 지시를 정해진 틀로(Task 4c 실험)`

#### 시나리오

v1.2.0-bl1130 합성 메일(1,135통)과 기존 문항(`qa_v2_*`, `qa_followups_v2`)의 채점 정보로 만든 여러 턴 대화다. 마지막 턴(탐침)이 앞 턴에서 답한 내용이나 사용자가 정한 조건을 다시 묻는다. 실제 대화는 15~33k 토큰이라 창(65,536)을 채우지 않으므로, 시나리오마다 "자동 압축 시점 %"를 낮춰 대화 중간에 압축이 일어나게 했다(문턱 = `(65,536 − qa_main 출력 8,192) × %`, 압축 없이 돌린 턴별 문맥으로 맞춤).

| 종류 | 시나리오 | 턴(탐침 포함) | 압축 | 확인하는 것 |
|---|---|---|---|---|
| 1 같은 주제 깊게 | C1-a B샘플 DR 회의 → 첫 턴 일시·장소 / C1-b EMC 페라이트 → 첫 턴 임피던스 | 5 / 5 | 자동 19% / 21% | 오래된 턴의 값 |
| 2 주제 바꿨다 돌아오기 | C2-a HPM-1200S 단가 → 효율맵 → 단가 / C2-b 4WD 방전 전류 정정 → SW → 전류 | 4 / 4 | 자동 19% / 16% | 앞 주제 값 |
| 3 스킬 다시 넣기 | C3-a 이번 주 이슈 → 작년 하반기 같은 형식 / C3-b 이번 주 요청 → 어제 답할 메일 | 3 / 3 | 자동 35% / 38% | `period_digest` 본문 중복 없음 |
| 4 턴 안 압축 | C4-a 동력계 고장 → 부식 전체 정리 / C4-b 차종별 이슈 → 일정 표 (`evidence_mode=direct`) | 2 / 2 | 자동 28% / 37% | 진행 중 질문 이어 가기 |
| 5 여러 번 압축 | C5-a 다이나모 예약 + 다섯 주제 / C5-b 충전구 손잡이 + 다섯 주제 → 첫 턴 | 7 / 7 | 자동 18% / 18% | 압축 위에 압축 |
| 6 수동 지시 | C6-a "HPM-1200S 단가 건만 남겨" / C6-b "그린로드 클레임 건만 남겨" | 4 / 4 | 수동(3턴 뒤) | 지시 반영(남길 것·뺄 것) |
| 7 모름 | C7-a MV7 오일 주기·EM180B 단가 모름 / C7-b 펌프 유량·합격 기준 미정 | 5 / 5 | 자동 18% / 26% | 모름을 사실로 옮기지 않기(must_not) |
| 8 정정 | C8-a 엘로빈 → "모레빈 R로 정정" / C8-b 지난주 → "이번 주로 정정" | 6 / 5 | 자동 18% / 46% | 정정한 조건 |

#### 조건

기준선 `run.sh`와 같다: `--today 2026-09-04T09:00:00+09:00`, `--endpoints nvidia:9`, `--judge local`(요약·정리 문항은 명령 규칙대로 외부 채점). 측정 폴더 `C:\Users\jinsu\mailmgr-eval\compact-exp\`(v1.2.0 사본), 실행 `run.sh 이름 [인수]`, 보고서 `reports/{base,v0,v1,v2,v3}.r{1,2,3}.jsonl`, 표 `tabulate.py`(모든 보고서를 지금 검사기로 다시 계산). 압축 없음(`--no-compact`) 1회, 프롬프트마다 3회. 원격 오류·한도(`internal`·`rate_limited`)로 실패한 행(v0 1, v2 7, v3 11)은 따로 세고 그 행만 `--resume`으로 다시 돌렸다(원본은 `reports/failed-backup/`). 다시 돌려도 실패한 v2 C8-b 1행은 지표에서 뺐다.

#### 먼저 고친 것: A 출력 상한(커밋 `fix: 메인 모델 요약의 출력 상한은 qa_main 값, 요약 글 상한은 지시와 교정으로`)

첫 v0 실행에서 A 요약 호출 132회 중 122회가 출력 상한 1,024토큰(`qa_compact` 값)에서 끊겨 대부분 B로 넘어갔다. 생각을 켠 모델이라 생각 토큰이 상한을 다 썼다. 조정자 결정(2026-12-01)으로 호출 상한은 `qa_main` 출력 최대 토큰, 요약 글 상한은 지시·교정 1회·줄 경계 자르기(`truncated`)로, 끊김은 대비책 이유 `length`로 남긴다(설계 [자동 압축](../design-docs/qa-context-management-design.md#자동-압축)). 아래 결과는 모두 고친 뒤다.

#### 프롬프트

- **v0**: 지금까지의 지시(고를 기준만 줌).
- **v1**: v0 + 세 문장("진행 중인 질문에 답하지 말고 대화 전체를 요약", "앞의 '대화 요약' 내용을 빠짐없이 이어 적기", "이미 답한 질문을 '확인되지 않음'으로 적지 않기").
- **v2**: 정해진 틀 `## 질문과 답`(모든 질문을 번호 붙여, 답의 핵심 값 — 사람·날짜·장소·수치·파일명·메일 제목 — 을 원문 표기로) / `## 사용자가 정한 조건·정정` / `## 확인 안 된 것`(여기에만) / `## 진행 중`, 그리고 v1의 세 규칙.
- **v3**: v2 + 질문마다 1~3줄, 보낸 사람 주소·스레드 기간·되풀이 메일 목록·긴 인용 빼기.

#### 결과(3회 평균, 괄호는 최소~최대)

| 프롬프트 | 탐침 정답 | must_keep | must_not 위반(검사기 / 줄 읽기) | 요약 출력 토큰 | 압축 시간(초) | 대비책 비율 | 압축 횟수 | 요약 자름 | 수동 지시 반영 | 지표 행 / 압축 없음 / 실패 |
|---|---|---|---|---|---|---|---|---|---|---|
| 압축 없음 | 75.0% | - | 0 / 0 | - | - | - | - | - | - | 16 / 16 / 0 |
| v0 | 76.1% (73.3~80.0) | 81.2% (78.6~84.4) | 0.33 / 0 | 2,572 (2,357~2,771) | 24.1 (20.9~29.3) | 0% | 2.46 | 2 | 4/6 | 46 / 2 / 0 |
| v1 | 75.6% (66.7~80.0) | 80.4% (75.6~83.3) | 0 / 0 | 3,537 (3,144~3,840) | 37.4 (35.1~39.0) | 0.9% (0~2.7) | 2.53 | 5 | 3/6 | 45 / 3 / 0 |
| **v2** | **81.9% (73.3~92.3)** | **89.2% (88.9~89.7)** | 0.67 / 0 | 2,758 (2,404~3,410) | 36.7 (26.8~51.3) | 0% | 2.11 | 0 | 4/6 | 43 / 4 / 1 |
| v3 | 79.7% (73.3~85.7) | 86.0% (78.9~91.1) | 0.67 / 0 | 2,439 (2,137~2,621) | 30.1 (29.4~30.6) | 0% | 2.13 | 0 | 5/6 | 44 / 4 / 0 |

종류별(3회 합, 탐침 정답·must_keep): 종류 1 v0 100%·75% → v2 100%·100%, 종류 5 v0 100%·83% → v2 100%·100%, 종류 8 v0 33% → v2 83%. 종류 4·7은 압축 없이도 틀리는 문항(종류 4 요약 항목 충족 0.58~0.67, 종류 7은 `unknown` 대신 `partial`)이라 프롬프트 비교에 쓰지 않았다. 지표는 압축이 한 번 이상 일어난 행만 넣었다(압축 없던 행은 따로 셈). 요약 캐시 읽기는 모두 70% 안팎(앞부분 재사용).

#### 원인 분석(v0 요약 글을 읽고 묶음)

1. **진행 중인 질문에 답해 버림**: 턴 중간 압축에서 요약이 대화 전체가 아니라 지금 질문의 답이 됨(C1-a 3턴).
2. **압축 위에 압축에서 앞 요약을 버림**: 두 번째 압축부터 앞 "대화 요약" 속 질문·답이 빠짐(C5-a 4턴 뒤, C2-b 3턴의 400 A, C4-b 첫 질문의 차종·값).
3. **이미 답한 사실을 "아직 확인되지 않음"으로 적음**: 탐침 앞 요약이 첫 턴에서 답한 일시·장소를 미확인으로 적어 다음 단계가 다시 찾거나 틀림(C1-a, C5-a).
- v1처럼 규칙 문장만 더하면 요약이 길어지기만 하고(출력 +38%, 자름 5회) 빠짐은 그대로였다. 틀(v2)로 "모든 질문을 번호로, 답의 핵심 값을 원문 표기로"를 강제해야 2·3이 줄었다. v3의 간결 규칙은 토큰을 줄였지만 must_keep 폭이 커졌다(종류 3 must_keep 56%).
- **must_not 위반**: 검사기가 잡은 줄(v0 1, v2 2, v3 2)을 모두 읽어 보니 "찾은 것: MV8 6만 km(MV8 한정)", "관련 원문: … L/min", "남은 일: … 확인"처럼 목록·맥락 줄이었고, MV7 주기나 펌프 유량을 값으로 단정한 요약은 없었다(실제 0건). 키워드 검사의 한계로 적는다.
- **압축 시간**: v2 3회차와 v3는 원격이 느린 때(18~19시 KST, 원격 호출 실패 InvalidResponse·시간 초과가 몰림)에 돌아 일반 턴 시간 중위도 약 50초 → 100~144초로 함께 늘었다. 요약 출력 토큰은 v0과 범위가 겹친다. 시간 차이는 프롬프트보다 원격 속도 탓으로 본다.
- **한계**: 실험은 문턱을 18~46%로 낮춰 압축을 일부러 일으켰다. 압축 뒤 문맥(약 6.5~7k)에 도구 결과가 붙으면 곧 다시 넘어 한 턴에 여러 번 압축했다(C8-a 2회차 10번 뒤 빈 답). 기본 100%에서는 이런 연속 압축이 드물다. 시나리오당 3회라 종류별 수치는 6행 기준이다.

#### 채택: v2

must_keep이 v2 세 회 모두(88.9~89.7%) v0의 가장 높은 회(84.4%)보다 높다(흔들림 밖). 탐침 정답은 평균 +5.8점이나 범위가 겹친다. must_not 실제 위반은 둘 다 0, 대비책·요약 자름은 늘지 않았고 요약 토큰도 범위가 겹친다. 압축 시간 증가는 위처럼 원격 속도로 설명된다. v3는 더 짧지만 must_keep이 v0 범위와 겹쳐 고르지 않았다.

### Task 4d: 이어 쓸 자료와 압축 실험

2026-12-01 사용자 결정에 따라 v2에 `## 이어 쓸 자료`를 더한 v4를 측정한다. 이전 답에 쓰지 않은 도구 결과 중 다음 질문에 도움 되는 부분을 요약 모델이 고른다. 메일 번호, 근거 번호, 제목, 보낸 사람, 날짜와 필요하면 원문 조각을 남기고 `## 질문과 답`에 적은 값은 되풀이하지 않는다.

종류 9는 압축 없이 1회, v2로 3회 측정한다. v4는 기존 16개와 종류 9 두 개를 3회씩 측정한다. 기존 16개에서 v4의 탐침 정답과 must_keep 평균이 v2 범위의 최솟값 이상이고, 요약 자름·장부 밖 인용·스킬 본문 중복이 늘지 않으며, 종류 9의 탐침 정답이 같거나 높을 때 v4를 채택한다.

#### 종류 9 시나리오

`reports/base.jsonl`의 첫 턴 검색 번호 범위와 `process.ledger`에서 도구가 읽은 메일을 찾았다. `answer_md`와 `mail_ids`를 대조해 해당 세부 값과 메일이 답에 빠진 것을 확인하고, 사본의 OKF 메일 본문 및 `qa/messages.jsonl`에서 정답·채점 근거를 정했다.

| 시나리오 | 첫 질문 → 다른 주제 → 탐침 | 압축 | 기존 보고서의 근거 |
|---|---|---|---|
| C9-a | EMC 페라이트 권고 → SW 배포·효율맵 → 박지훈 회신의 재시험 차량 반입 마감 4월 24일 17시 | 자동 20% | C1-b 첫 턴 검색 결과 [4], 메일 739(E04-M09) |
| C9-b | 유럽 4WD 항속형 방전 전류 → SW 배포·레졸버 오프셋 → 이수연 회신의 후륜 최대 출력 210 kW·DC 입력 정격 350 A | 자동 15% | C2-b 첫 턴 검색 결과 [8], 메일 172(C01-M08) |

측정 사본의 `make_scenarios.py`에서 전체 18개 시나리오를 생성한다. 종류 9만 실행할 때는 같은 `qa/` 폴더의 `compact_scenarios_kind9.json`을 쓴다. 탐침은 답변 평가의 사실 문항으로 채점하고, must_keep은 마지막 요약에 해당 값이 남았는지 검사한다.

새 무압축 기준 `reports/base-kind9.jsonl`에서는 두 탐침 모두 맞았다. C9-a는 첫 턴에서 메일 739를 다시 읽었고 그때 답에는 마감이 없었다. C9-b는 첫 턴에 메일 172를 읽지 않았고 탐침에서 다시 찾아 답했다. C9-b에서 처음 읽고 답에 쓰지 않은 근거는 위의 기존 C2-b 기록에서 확인했다.

#### 측정 조건

Task 4c와 같은 `compact-exp` 사본, 기준 시각 `2026-09-04T09:00:00+09:00`, 원격 `nvidia:9`, `--judge local`을 썼다. 요약·정리 문항은 기존 명령 규칙대로 외부 채점한다. 기존 16개의 v2는 Task 4c의 `reports/v2.r{1,2,3}.jsonl`을 재사용했다. 새 실행은 `reports/v2-kind9.r{1,2,3}.jsonl`과 `reports/v4.r{1,2,3}.jsonl`에 저장한다. 실행과 집계는 사본의 `run_task4d.py`, `tabulate_task4d.py`를 쓴다.

Task 4c처럼 압축 실험의 품질 지표는 압축이 한 번 이상 일어나고 실행에 성공한 행으로 계산한다. 회차별 지표의 평균과 최솟값·최댓값을 적는다. 일반 턴 시간은 같은 보고서에서 압축이 없던 턴의 중위수를 회차별로 구한다.

종류 9는 탐침에서 다시 검색해도 정답으로 채점된다. 탐침에서 자료를 다시 찾은 뒤 같은 턴에 압축되면 그 자료도 마지막 요약의 must_keep에 잡힌다. 첫 턴 도구·답변과 탐침 전 요약을 함께 확인해 처음 자료를 보존한 경우를 구분한다.

종류 9의 탐침은 v2·v4 모두 6/6이었다. 두 프롬프트 모두 C9-a 3회차에 첫 턴에서 메일 739를 읽고 당시 답에서 마감을 생략했으나, 두 요약 모두 탐침 전에 마감을 보존하지 못했다. C9-b는 v2 3회차에서만 메일 172가 첫 턴 도구 결과에 있었고, 그때는 값도 첫 답에 포함됐다. 두 시나리오 모두 탐침 턴에서 도구로 근거를 다시 찾았으며, 이 표본으로는 새 칸이 처음 본 미답변 값을 보존하는 효과를 확인하기 어렵다.

#### 결과

3회 평균이며 괄호는 회차별 최솟값~최댓값이다. 무압축 기준은 1회다.

| 시나리오 | 지시 | 탐침 정답 | must_keep | 요약 출력 토큰 | 압축 시간(초) | 일반 턴 시간 중위수(초) | 요약 자름 | 장부 밖 인용 | 스킬 본문 중복 | 지표 / 압축 없음 / 실패 행 |
|---|---|---|---|---|---|---|---|---|---|---|
| 기존 16개 | v2 | 81.9% (73.3~92.3) | 89.2% (88.9~89.7) | 2,758 (2,404~3,410) | 36.7 (26.8~51.3) | 64.6 (24.2~133.2) | 0 (0~0) | 1.00 (0~3) | 0.67 (0~1) | 43 / 4 / 1 |
| 기존 16개 | v4 | 81.4% (68.8~90.9) | 89.3% (85.4~93.9) | 3,728 (3,676~3,787) | 46.0 (42.5~51.8) | 108.4 (105.2~111.9) | 0.33 (0~1) | 0 (0~0) | 0.33 (0~1) | 40 / 6 / 2 |
| 종류 9 | 압축 없음 | 100.0% | — | — | — | 23.0 | — | — | — | 2 / 2 / 0 |
| 종류 9 | v2 | 100.0% (100~100) | 66.7% (50.0~100) | 2,100 (1,398~2,934) | 25.3 (11.6~34.9) | 39.4 (11.1~76.4) | 0 (0~0) | 0 (0~0) | 0 (0~0) | 6 / 0 / 0 |
| 종류 9 | v4 | 100.0% (100~100) | 83.3% (50.0~100) | 2,575 (1,745~3,972) | 37.1 (36.3~38.5) | 73.0 (45.3~94.8) | 0 (0~0) | 0 (0~0) | 0 (0~0) | 6 / 0 / 0 |
| 전체 18개 | v4 | 83.7% (72.2~92.3) | 88.8% (81.5~94.9) | 3,594 (3,462~3,813) | 44.9 (41.8~49.9) | 96.6 (79.1~105.7) | 0.33 (0~1) | 0 (0~0) | 0.33 (0~1) | 46 / 6 / 2 |

v2 종류 9의 실행 실패는 없었다. v4 최초 실행에서 원격 실패 10행(`internal` 5, `rate_limited` 5)만 `--resume`으로 다시 돌려 9행이 성공했다. 원본은 `reports/failed-backup/task4d-v4-20261201-232511/`에 있다. 재개 뒤 남은 2회차 C4-a(`rate_limited`)와 원격 오류로 확인되지 않은 C8-b(`verify_failed`)는 지표에서 제외했다. v4의 최초 실행과 재개는 합쳐 약 115분 걸렸다.

#### 채택 판단

**v2를 유지한다.** 기존 16개에서 v4 평균 탐침 정답 81.4%와 must_keep 89.3%는 각각 v2 최솟값 73.3%, 88.9% 이상이었다. 장부 밖 인용은 합계 3 → 0건, 스킬 본문 중복은 2 → 1건이었고 종류 9 정답은 두 지시가 같았다. v4 3회차 C8-b의 탐침 턴에서 요약이 한 번 잘려 v2의 0건보다 늘었다.

기존 16개에서 요약 출력은 회차 평균 2,758 → 3,728토큰으로 35% 늘었다. v4 C9-a 3회차 요약에서는 `## 질문과 답`의 임피던스와 SW 배포 주소가 새 칸에 다시 적힌 경우도 확인했다. 압축 시간은 36.7 → 46.0초였고 일반 턴 시간 중위수도 64.6 → 108.4초로 늘어 원격 응답 속도 차이가 섞였다.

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

**Files:** `docs/ARCHITECTURE.md`, `docs/CHANGELOG.md`, `overview/index.html`, `docs/design-docs/agent-qa-design.md`(대화 저장·이어 묻기 절이 새 설계를 가리키게), `docs/design-docs/data-model-design.md`(파일 3개), `AGENTS.md`(압축 벤치마크 명령), `docs/exec-plans/index.md`, 이 계획(완료 표시)

- [x] **Step 0:** `master`의 파서 변경을 `qa-context`에 병합했다(`8194e19`, 충돌 없음). 병합 직후 `uv run pytest`에서 3,157개가 통과하고 146개를 건너뛰었다.
- [x] **Step 1:** 문서 갱신(코드 확인 → ARCHITECTURE → overview 순서). 설계 문서의 저장·삭제·동시 실행 설명을 코드와 맞추고, OKF 헤더·내부 링크와 개요서의 로컬 로딩 및 SVG 선택을 확인했다.
- [x] **Step 2:** 병합 전 시험. `uv run pytest` 3,157개 통과(146개 건너뜀), `-m "slow and not timing"` 18개 통과(33개는 시험 PST 없음으로 건너뜀), `-m timing -n 0` 57개 통과. 브라우저 시험은 94개 통과·2개 실패인데, 두 실패(`test_setup_next_is_enabled_after_first_searchable_wave`, `test_quality_candidates_adoption_run_and_disable`)는 `master`(`bae8eb9`)에서도 같게 실패한다(화면 문구에 "(인용에서 되살린 이전 메일 포함)"이 붙음, "질문 후보 만들기" 단추 없음). 로컬 LLM 시험(`MAILMGR_TEST_LLM=1`)은 3,242개 통과·2개 실패: `test_local_e2e[native]`는 로컬 모델의 검색 호출 횟수가 흔들리는 시험이라 `master`도 4번 중 1번 같은 모양으로 벗어났고, `test_interpretation_gpu_wait`은 측정과 겹친 부하 때문이며 혼자 다시 돌리면 통과한다. ruff·format·lint-imports·mypy·화면 lint·typecheck·build는 통과.
- [x] **Step 3: 측정**: `v1.2.0-bl1130`의 데이터·설정·문항 사본 `C:\Users\jinsu\mailmgr-eval\qa-context-t7`에서 기준선과 같은 조건으로 `qa eval`을 실행했다. 결과는 아래 [측정 결과](#측정-결과)에 적었다.
- [x] **Step 4:** `graphify update .`, 커밋 `docs: 질문 탭 문맥 관리 반영과 측정`

#### 측정 결과

조건: 기준선 `run.sh`와 같다. 문항 `qa_v2_dev`·`qa_v2_test`·`qa_v2_list_dev`·`qa_v2_list_test`·`qa_timepoint_v2`와 이어 묻기 `qa_followups_v2`(347문항), `--repeat 3 --today 2026-09-04T09:00:00+09:00 --at final --seed 1 --judge local --endpoints nvidia:9`(요약·정리 문항은 기준선처럼 외부 채점). 보고서는 `reports/qa-context-t7.r{1,2,3}.jsonl`. 원격 한도·순간 오류로 실패한 행은 기준선과 같이 오류 행만 지우고 `--resume`으로 다시 돌렸고, 남은 실패는 3회차 `rate_limited` 1행이다(기준선은 7행). 비교는 `qa track --base bl1130.r{1,2,3} --new qa-context-t7.r{1,2,3} --json reports/t7-track.json`.

| 지표 | 기준선 `v1.2.0-bl1130` | `qa-context` |
|---|---|---|
| 한 턴 정답 수 / 343 | 279.0 (278~281) | 279.3 (266~286) |
| 회차별 한 턴 정답 | 281 · 278 · 278 | 286 · 266 · 286 |
| 한 턴 사실 등 정답 수 / 270 | 236.7 (236~237) | 238.3 (232~242) |
| 한 턴 요약·정리 합격 수 / 73 | 42.3 (41~44) | 41.0 (34~45) |
| 이어 묻기 대화 정답률 / 4 | 75.0% | 75.0% |
| 이어 묻기 두 번째 이후 턴 정답률 / 7 | 81.0% (71.4~85.7) | 71.4% |
| 턴당 입력 토큰 평균 | 62,884 | 69,685 |
| 턴당 입력 토큰 중위수 | 47,713 | 48,023 |
| 이어 묻기 두 번째 이후 턴 입력 토큰 평균·중위 | 78,450 · 57,483 | 55,783 · 50,098 |

`qa track` 기대 정답 합 차이는 +0.33이다. 흔들림 밖 얻음은 한 턴 10건(QA-B10-01, QA-V11-C02, QA-V11-H1-10, QA-V11-NF-05, QA-V12-L-11, QA-V12-R-03, QA-V12-W-01, QA-V12-Y-01, QA-V12-Z15-03, QA-V12-Z6-02), 잃음은 한 턴 35건이다(EXT-TS-03, EXT-TS-05, QA-B07-06, QA-B10-02-R2, QA-B10-16, QA-E04-02-R2, QA-P02-02, QA-V11-A04-01, QA-V11-C03, QA-V11-C15-R2, QA-V11-D04-01, QA-V11-E-03, QA-V11-E-04, QA-V11-F-10, QA-V11-G-03, QA-V11-H1-03-R2, QA-V11-H2-02, QA-V11-L-07-R2, QA-V11-NF-02, QA-V12-K-02, QA-V12-K-04, QA-V12-L-02, QA-V12-L-08, QA-V12-L-09, QA-V12-L-13, QA-V12-N-06, QA-V12-O-02, QA-V12-S-01, QA-V12-Y-04, QA-V12-Z10-02, QA-V12-Z15-04, QA-V12-Z16-02, QA-V12-Z3-01, QA-V12-Z3-03, QA-V12-Z7-02). 잃음은 모두 기준 3/3이던 문항으로, 새 묶음에서 2/3이 30건, 1/3이 4건(QA-V11-C03, QA-V11-G-03, QA-V11-H1-03-R2, QA-V12-O-02), 0/3이 QA-B10-16 1건이다.

한 턴 판단: 평균이 같아 흔들림으로 받아들였다. 잃음이 얻음보다 많은 것은 새 묶음의 회차 간 차이(266~286)가 커진 탓으로 본다. 잃음은 기준 3/3에서 한 번만 틀려도 잡히고 얻음은 기준 0/3이 필요해 비대칭이다. 2회차에서만 틀린 14문항은 모름 3, 요점 누락 5, 로컬 채점 오판 3(답은 맞음, 예: QA-V12-Z7-02 "이준호"), 요약 불합격 4로 모양이 제각각이다. 답은 모두 해당 질문 내용이라 동시 실행 대화끼리 섞인 흔적은 없다. 2회차의 평균 시간·모름 수·호출 수·토큰도 다른 회차와 비슷하다. 한 턴 평균 입력 토큰이 늘었지만 중위수는 같아 일부 긴 문항의 영향이다.

이어 묻기 판단: 두 번째 이후 턴의 차이는 QA-V12-T-01 3턴("그거 팀장님한테 보고했어?") 하나뿐이다. 나머지 T-02·T-03·T-04의 두 번째 이후 턴은 두 묶음 6회 모두 맞았다. 기존 보고서만으로(새 원격 호출 없이) 이 턴을 확인한 결과, 문맥 이어 쓰기·압축의 결함이 아니라 2턴 해석과 채점의 흔들림이다.

- 압축: 이어 묻기 12개 대화의 모든 턴에서 `qa_compact` 호출이 없고 `qa_main` 호출 수가 메인 호출 수와 같다. 메인 호출당 입력은 3턴에서 약 3만 토큰으로 `num_ctx` 65,536보다 훨씬 작다. 턴당 입력 토큰 222k → 91k는 압축이 아니라 기준선 2회차 3턴이 메인 호출을 5번(새 묶음은 3~4번) 한 차이다. 턴 입력 토큰은 그 턴 모든 호출의 합이다.
- 1·2턴 문맥: 정답의 근거 메일(V12-L31-M10, 9월 2일 박지훈 → 이수연 팀장 아노다이징 사양)은 1턴의 이번 주 목록에 들어 있다. 새 묶음은 이를 3턴 장부에 그대로 이어받았다(기준선은 턴마다 장부가 새로 시작해 3턴 장부에 없다). 그러나 2턴 "그중 inverter 건만 자세히."의 기대 답은 EG250A 냉각수 누설(HV-INV-250 인버터)인데, 기준선·새 묶음 6회 모두 이를 "인버터 공용화 부품 원가 취합"(8월 31일 박지훈 공유 메일) 건으로 해석해 2턴이 틀렸다.
- 3턴: 6회 모두 2턴에서 고른 원가 취합 메일·스레드(thread 6)를 다시 열고(`explore`·`thread_status`) "인버터 원가 취합 팀장 보고"로 `semantic_search`했다. 그 스레드에는 팀장 보고 메일이 없으니 "확인할 수 없다"고 답했다. 기준선 2·3회차도 같은 내용("보고된 내용은 없습니다", "보고한 기록은 확인되지 않습니다")이고, 기대 메일 V12-L31-M10을 인용하지 않았다. 다만 외부 채점이 요점 1개를 충족으로 보아 합격했다. 즉 기준선의 2/3은 같은 오답에 대한 채점 흔들림이며, 새 묶음 0/3과 답의 실질 차이는 없다.
- 남은 과제(이번 변경과 별개): 2턴의 "inverter 건" 해석. 1턴 답에 EG250A 인버터 냉각 이슈가 있어도 이번 주 메일 중 제목에 "인버터"가 있는 원가 취합 건을 고른다. 이어 쓰기로 1턴 장부가 남아 있으니, 앞 턴 답의 항목에서 지시 대상을 고르게 하는 지시 개선 후보다.
