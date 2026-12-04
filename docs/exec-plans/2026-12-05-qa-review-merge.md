---
type: Execution Plan
title: 답 검토 합치기
description: 제출 뒤 점검(규칙 4·11·12·5)과 근거 확인을 review 노드 하나로 합치고, 사유를 묶어 턴당 최대 2번 되돌려 메인 호출 수와 응답 시간을 줄인다
status: planned
last_updated: 2026-12-05
---

# 답 검토 합치기 구현 계획

> **에이전트 작업자에게:** 이 계획은 작업 단위로 실행한다(superpowers:executing-plans 또는 subagent-driven-development). 단계는 `- [ ]` 상자로 표시한다. 계획과 설계 절을 함께 읽는다.

**Goal:** 한 답이 여러 점검에 걸려도 사유를 한 메시지로 묶어 되돌리고(턴당 최대 2번), 세 번째 제출은 문제 문장을 지우고 받는다.

**Architecture:** `graph.py`의 `response()` 안 제출 관문(규칙 4·11·12·5)과 `check_evidence` 노드를 새 `review` 노드 하나로 옮긴다. 사유 묶음과 되돌림 문구는 순수 모듈 `features/qa/review.py`가 만든다. `agent`는 형식 검사(규칙 3)와 근거 없는 답 판정까지만 한다.

**Tech Stack:** Python 3.12, LangGraph `StateGraph`, pytest(가짜 `FakeLlm`), React(`web/src/qa-process.tsx`)

**Spec:** [질문 탭 설계 — 답 검토 합치기](../design-docs/agent-qa-design.md#답-검토-합치기-2026-12-05-사용자-결정-승인-대기). 계획과 설계가 다르면 설계를 따르고 조정자에게 알린다.

## 측정한 출발점

2026-12-04 분석(`qa-route-dev`, nvidia nemotron, 225턴 × 2묶음): 모호한 턴을 뺀 120~132턴 중 61~63%에서 메인 응답이 한 번 이상 거부됐고, 거부된 메인 호출이 전체 시간의 12~15%였다. 거부가 있는 턴의 시간 중앙값은 49.8초, 없는 턴은 23.5초였다. 이 중 규칙 3 거부와 규칙 4 거부의 비율은 기록이 없어 나누지 못했다.

## 전역 제약

- 자동 시험은 가짜 LLM이나 로컬 모델만 쓴다. 외부 API·`codex exec`를 시험에 붙이지 않는다.
- Python은 `uv run`(프로젝트 `.venv`)으로만 실행하고 전역 설치를 하지 않는다.
- `features/qa`는 다른 기능 모듈이나 `app/`을 import하지 않는다(`uv run lint-imports`).
- 사용자·모델에게 보이는 글은 한국어이며, 설계가 "지금 문구 그대로"라고 한 단락은 기존 문자열을 바꾸지 않는다.
- 되돌림 상한 `MAX_SENDBACKS = 2`, 되돌림 가능 최소 남은 시간 `COVERAGE_MIN_S = 30`(기존 값).
- 규칙 3(`submit_answer` 강제)·근거 확인·답 점검·자동 검색의 판정 방식과 프롬프트 파일은 바꾸지 않는다.
- 작업마다 커밋한다. 브랜치는 `qa-review-merge`. 커밋 메시지 끝에 저장소 규칙의 공동 저자 줄을 붙인다.

## 시험에서 다루지 않아 놓치기 쉬운 것

1. 첫 제출에 근거 확인이 실패(`VerifyFailed`)하면 다른 사유가 있어도 턴이 실패해야 한다(규칙 6). 작업 3의 시험 `test_verify_failure_on_first_pass_fails_turn`.
2. 검토 중(근거 확인·답 점검 호출 사이) 중지 요청은 `InterruptedError`로 바로 멈춰야 한다. 작업 3의 시험 `test_cancel_during_review_stops`.
3. 글로 낸 답(근거 번호를 인용한 글 응답)도 `submit_answer`와 똑같이 검토를 거친다. 도구 호출 ID가 없으므로 도구 결과 메시지를 붙이지 않는다. 작업 3의 시험 `test_written_answer_goes_through_review`.
4. 이미 저장된 옛 실행 사건(`outcome`이 `unsourced`·`forced_search`·`plan`·`coverage`·`verify`인 `draft`, 단계 이름 `verify`)도 화면에 지금처럼 보여야 한다. 작업 4의 시험.
5. 근거 방식 `direct`의 자동 검색은 지금처럼 검색 요약(`search_summaries`)을 남겨 다음 호출에서 조각 글을 줄인다. 작업 3에서 `test_forced_search.py`의 direct 시험이 그대로 통과해야 한다.

---

### 작업 1: 설계 문서 확정(docs-first)

**Files:**
- Modify: `docs/design-docs/agent-qa-design.md` — "코드가 강제하는 규칙" 4·5·11·12, "실행 흐름" 그림, "근거 확인"의 되돌림 항목, "답 점검"의 되돌림·건너뜀·기록 항목, 새 절 제목의 "승인 대기"

- [ ] **단계 1:** 새 절 제목에서 ", 승인 대기"를 빼고, 그 절 첫 문단의 "승인되면 … 고친다" 문장을 "이 절이 …를 대신한다"로 바꾼다.
- [ ] **단계 2:** 규칙 4·5·11·12의 "한 번 되돌린다/한 턴에 한 번" 문장을 "[답 검토](#답-검토-합치기-…)에서 다른 사유와 묶어 되돌린다(턴당 최대 2번, 자동 검색은 턴에 한 번)"로 고친다. 근거(측정 기록) 문단은 그대로 둔다. 기록 형식(`check_plan`·`check_coverage`·`check_evidence`)을 말하는 문장은 `review` 단계 기록으로 바꾼다.
- [ ] **단계 3:** "실행 흐름" 그림의 `submit_answer ──▶ …` 줄과 `근거 확인(qa_verify)` 줄을 `review`(자동 검색 → 근거 번호 → plan → 근거 확인 → 답 점검, 묶어 되돌림 최대 2번) 한 단계로 바꾼다.
- [ ] **단계 4:** "근거 확인"의 "근거 확인 뒤 부족하면 메인으로 한 번 되돌림" 항목과 "답 점검"의 되돌림·건너뜀·세기와 기록 항목을 새 절을 가리키는 한두 줄로 줄인다. 판정 방식(입력·응답 형식) 설명은 남긴다.
- [ ] **단계 5:** 확인: `grep -n "check_plan\|check_coverage\|check_evidence\|한 턴에 한 번" docs/design-docs/agent-qa-design.md` 결과가 자동 검색(턴에 한 번)과 측정 기록 문맥뿐이다.
- [ ] **단계 6:** 커밋 `docs: 답 검토 합치기 설계 확정`

### 작업 2: 되돌림 문구와 사유 묶음(순수 모듈)

**Files:**
- Create: `src/mailmgr/features/qa/review.py`
- Modify: `src/mailmgr/features/qa/coverage.py` — `plan_correction`·`coverage_correction` 삭제(`previous_submission`은 남김)
- Modify: `src/mailmgr/features/qa/graph.py` — `correction`·`_evidence_correction`·`VERIFY_GUIDANCE`·`VERIFY_REASON`·`FORCED_SEARCH_NOTICE`를 `review.py`로 옮기고 graph는 import
- Test: `tests/features/qa/test_review.py`(새), `tests/features/qa/test_coverage.py`(삭제한 함수 시험 정리)

**Interfaces:**
- Produces:
  ```python
  MAX_SENDBACKS = 2

  @dataclass(frozen=True)
  class Findings:
      forced: str | None = None                       # 자동 검색 결과 글(있으면 이 차례의 유일한 사유)
      unsourced: tuple[str, ...] = ()                 # 근거 번호 없는 문장
      numbers: tuple[int, ...] = ()                   # 지금까지 받은 근거 번호(규칙 4 단락용)
      plan_pending: tuple[tuple[int, str], ...] = ()  # (목록 번호, 항목 글)
      unsupported: tuple[Unit, ...] = ()              # 사유에 넣기로 정한 받쳐지지 않은 단위만
      missing: tuple[str, ...] = ()                   # 답 점검이 찾은 빠진 항목
      @property
      def any(self) -> bool: ...
      def reasons(self) -> list[dict[str, object]]: ...  # 실행 사건 draft.reasons

  def review_message(findings: Findings, answer: str, not_found: Sequence[str], remaining: int) -> str: ...
  def coverage_answer(draft: Draft, kept: Sequence[int]) -> str: ...
  ```
  `reasons()`의 원소: `{"kind":"forced_search"}`, `{"kind":"unsourced","count":n}`, `{"kind":"plan","missing":[글…]}`, `{"kind":"verify","removed_count":n}`, `{"kind":"coverage","missing":[…]}`. 비어 있는 사유는 넣지 않고 이 순서를 지킨다.

- [ ] **단계 1: 실패하는 시험 작성** (`test_review.py`)
  - `test_message_orders_paragraphs_and_states_remaining`: 자동 검색을 뺀 네 사유를 모두 채운 `Findings`. `review_message(f, "답 [1]", ["검수일"], 2)`의 각 단락 시작 문구가 이 순서로 나온다: `"아래 문장 끝에 근거 번호가 없어 답변에 넣을 수 없습니다."` → `"하위 질문 목록에 끝나지 않은 항목이 있습니다:"` → `"근거 확인에서 아래 단위를 뺐습니다."` → `"제출한 답이 질문의 아래 항목에 답하지 않았습니다."` → `"이전에 제출한 답:\n답 [1]\n이전 not_found: 검수일"` → `"다시 낼 수 있는 기회: 2번 남음"`. `"이전에 제출한 답:"`은 한 번만 나온다.
  - `test_forced_message_has_only_search_paragraph`: `Findings(forced="[3] 근거 글", unsourced=("x",))`이면 메시지에 `FORCED_SEARCH_NOTICE`와 `"[3] 근거 글"`이 있고 `"근거 번호가 없어"`는 없다.
  - `test_limits_are_kept`: 근거 번호 없는 문장 7개 중 5개만, 각 120자까지. 빠진 항목 7개 중 5개만.
  - `test_reasons_lists_only_present_kinds`: `Findings(unsourced=("a","b"), missing=("검수일",)).reasons() == [{"kind":"unsourced","count":2},{"kind":"coverage","missing":["검수일"]}]`.
  - `test_coverage_answer_keeps_unsourced_and_drops_unsupported`: `parse_draft("A입니다 [1]\nB입니다 [2]\nC입니다", known={1,2})`, `kept=[0]`이면 결과에 `"A입니다 [1]"`과 `"C입니다"`가 있고 `"B입니다"`는 없다.
- [ ] **단계 2:** `uv run pytest -m "slow or not slow" tests/features/qa/test_review.py -q` → 모듈이 없어 실패.
- [ ] **단계 3: 구현.** 단락 문구는 지금 문자열을 그대로 옮긴다. 각 단락 끝의 "submit_answer로 다시 제출하세요/내세요" 같은 꼬리 문장은 빼고, 마지막에 `previous_submission(answer, not_found)`와 `"고쳐서 submit_answer로 다시 내세요. 다시 낼 수 있는 기회: {remaining}번 남음"`을 한 번 붙인다. `VERIFY_GUIDANCE`는 근거 확인 단락 끝에 둔다. `coverage_answer`는 `kept_markdown(draft, kept)` 뒤에 `draft.unsourced`를 줄마다 덧붙이고 양끝 공백을 없앤다.
- [ ] **단계 4:** 같은 명령으로 통과를 확인하고, `uv run pytest tests/features/qa/test_coverage.py -q`가 통과하도록 삭제한 함수의 시험을 정리한다(문구 시험은 `test_review.py`로 옮긴 것으로 대신).
- [ ] **단계 5:** 커밋 `feat: 답 검토 사유 묶음과 되돌림 문구`

### 작업 3: review 노드

**Files:**
- Modify: `src/mailmgr/features/qa/graph.py` — `_State`, `response()`, `agent`, `check_evidence` → `review`, `compose_answer`, 그래프 간선, `run()`의 진행 단계 이름
- Test: `tests/features/qa/test_review_graph.py`(새), 기존 `test_graph.py`·`test_forced_search.py`·`test_verify_retry.py`·`test_events.py`·`test_trace_numbers.py`·`test_answer_kinds.py`와 `tests/test_qa_api.py` 중 옛 순서·옛 기록을 기대하는 시험

**Interfaces:**
- Consumes: 작업 2의 `Findings`, `review_message`, `coverage_answer`, `MAX_SENDBACKS`, `FORCED_SEARCH_NOTICE`.
- Produces(다른 작업·화면이 읽는 값):
  - 노드 이름 `review`. `verify` 노드는 없다. 진행 단계 이름에 `review`가 나오고 `finalize` 다음은 `review`다.
  - `_State`에서 `rejected`·`checked`·`plan_checked`·`retry_from`을 빼고 `reviews: int`(쓴 되돌림 수), `passes: int`(검토 차례 수), `best: _Verified | None`을 더한다. `forced_search_attempted`·`verified`·`unsourced`·`submit_id`는 남긴다.
  - 실행 과정 `steps`: 검토 차례마다 `{"tool":"review","pass":n,"forced":bool,"unsourced":int,"plan_pending":int,"removed":int,"uncovered":int|None,"sent_back":bool,"seconds":float}`. `check_plan`·`check_coverage`·`check_evidence`는 더 내지 않는다. `removed`는 근거 확인이 받치지 않은 단위 수(사유에 넣었는지와 무관), `uncovered`는 답 점검을 안 했거나 실패하면 `None`.
  - 실행 사건: 검토가 `draft`를 낸다. 되돌리면 `outcome:"review"`와 `reasons`(작업 2), 받으면 `"accepted"`(마무리면 `"final"`). `attempt`는 `observed.main_calls`. `verify` 사건은 근거 확인을 부를 때마다 지금 형식 그대로 낸다. `agent`는 형식 거부(`"invalid"`) 사건만 낸다.

**그래프:** `prepare → agent`; `agent → tools | review | finalize | compose`(`compose`는 `best`로 끝낼 때); `tools → agent`; `finalize → review`; `review → agent | compose`; `compose → END`.

**review 한 차례(설계 "한 번의 검토"를 그대로 구현):**
- 근거 없는 답(`state["unsourced"]`)은 지금 `check_evidence`처럼 바로 받는다(기록·사건은 지금과 같게 `accept_unsourced` 단계와 `accepted`).
- `can = state["reviews"] < MAX_SENDBACKS and can_send_back(state["final"])`.
- `can`이고 자동 검색 조건(지금 `response()` 1138~1149행의 조건과 같음)이 맞으면 `force_search()`. 결과가 있으면 그 결과만으로 되돌린다. `direct` 모드의 검색 요약 처리도 지금 코드를 그대로 옮긴다. 실패(None)면 아래로 이어 간다.
- `unsourced = draft.unsourced`. `plan_pending`은 `can`이고 `executor.plan`이 있을 때만.
- 근거 확인: `verify(..., prior=decisions)`. `decisions`는 이 턴의 모든 앞 차례 판정(`verification_key(unit) → 받침 여부`)을 모은 사전이고 차례마다 갱신한다. 근거 번호 단 단위가 없으면 부르지 않는다.
- 답 점검: `can`이고 `not (draft.units and not kept)`이면 `check_coverage(coverage_answer(draft, kept), not_found)`. 지금의 `check_coverage` 도우미를 쓰되 `executor.steps`에 `check_coverage` 단계를 더하지 않게 고친다.
- 근거 확인 사유는 받치지 않은 단위가 있고 `(not kept) or missing`일 때만 `Findings.unsupported`에 넣는다.
- `findings.any and can`이면 되돌린다: `submit_id`가 있으면 `ToolMessage("검토 뒤 다시 제출해야 합니다.")`, 이어 `HumanMessage(review_message(..., remaining=MAX_SENDBACKS - reviews))`. 붙이는 메일은 지금처럼 답이 인용한 근거의 메일. 상태: `reviews += 1`, `draft=None`, `submit_id=None`, `best` 갱신.
- 아니면 받는다: 이번 답(받친 단위)과 `best` 중 받친 단위가 많은 쪽(같으면 이번 답)을 `verified`로.
- `best`는 차례마다 "이번 답의 받친 단위만 남긴 `_Verified`"와 기존 `best` 중 받친 단위가 많은 것. `agent`에서 메인 호출 실패·시간 한도·호출 한도로 끝날 때 `best`가 있으면 `{"verified": best}`로 `compose`에 간다(지금 `retry_from` 자리 모두).

- [ ] **단계 1: 실패하는 시험 작성** (`test_review_graph.py`, `fakes.setup`·`covered`·`tool` 사용, 시계는 `Budget(clock=lambda: 0)`)
  - `test_bundles_reasons_into_one_sendback`: `plan`(항목 하나 `done=False`) + `thread_status` 뒤, 근거 번호 있는 문장 하나와 없는 문장 하나를 낸 제출. 답 점검은 `covered("검수일")`. 메인에 돌아간 마지막 `HumanMessage` 하나에 네 단락 중 근거 번호·plan·빠진 항목 단락이 모두 있다. 첫 차례 모델 호출 순서는 `qa_verify` → `qa_coverage`다. `steps`의 첫 `review`는 `sent_back=True, unsourced=1, plan_pending=1, uncovered=1`이다.
  - `test_two_sendbacks_then_third_submission_strips`: 세 번 모두 근거 번호 없는 문장이 섞인 제출. `review` 단계의 `sent_back`이 `[True, True, False]`이고, 세 번째 차례에는 `qa_coverage` 호출이 없으며, 최종 답에서 그 문장이 빠지고 `removed_count >= 1`이다. 두 번째 되돌림 메시지에 `"다시 낼 수 있는 기회: 1번 남음"`.
  - `test_forced_search_pass_sends_only_search_and_counts`: 도구 없이 낸 제출 → 자동 검색 결과로 되돌림(메시지에 `FORCED_SEARCH_NOTICE`, `"근거 번호가 없어"` 없음). 그 차례에 `qa_verify`·`qa_coverage` 호출이 없다. 다음 제출이 근거 번호 없는 문장을 가지면 한 번 더 되돌리고(`reviews`=2), 그다음은 받는다.
  - `test_unsupported_alone_is_not_sent_back`: 두 단위 중 하나를 근거 확인이 빼고 답 점검이 빠진 항목 없음 → 되돌리지 않고 받으며 `removed_count == 1`(후보 10 기각 유지).
  - `test_unsupported_with_missing_part_is_sent_back`: 하나를 빼고 답 점검이 `covered("담당자")` → 메시지에 `"인용한 근거만으로 이 문장 전체가 받쳐지지 않았습니다"`와 `"담당자"`. `qa_coverage` 입력 `answer`에 뺀 단위 글이 없다.
  - `test_coverage_skipped_when_all_units_removed`: 모든 단위를 근거 확인이 뺌 → 그 차례에 `qa_coverage` 호출 없이 근거 확인 사유로 되돌림.
  - `test_resubmission_reuses_earlier_verdicts`: 두 번째 제출이 첫 제출 단위 하나를 그대로 두고 하나를 더하면 두 번째 `qa_verify` 입력에는 새 단위 하나만 있다.
  - `test_best_earlier_answer_wins_when_last_keeps_fewer`: 첫 차례 받친 단위 2개(빠진 항목으로 되돌림), 두 번째 차례 받친 단위 1개 → 최종 답은 첫 답의 두 단위다.
  - `test_main_failure_after_sendback_uses_best`: 되돌린 뒤 메인 호출이 `TimeoutError`(남은 시간 0) → 첫 차례 받친 단위로 답한다.
  - `test_no_sendback_when_time_short`: 남은 시간 < 30초인 시계 → 자동 검색·plan·답 점검 없이 근거 확인만 하고, 근거 번호 없는 문장을 빼고 받는다.
  - `test_finalize_goes_through_review_without_sendback`: `max_calls=1` → `finalize` → `review`(되돌림 없음) → `compose`. 진행 단계에 `review`가 있고 `verify`는 없다.
  - `test_verify_failure_on_first_pass_fails_turn`, `test_cancel_during_review_stops`, `test_written_answer_goes_through_review`(위 "놓치기 쉬운 것" 1~3).
  - `test_events_report_review_reasons`: 되돌림 `draft` 사건의 `outcome == "review"`, `reasons`의 `kind` 목록이 사유 순서와 같다.
- [ ] **단계 2:** `uv run pytest -m "slow or not slow" tests/features/qa/test_review_graph.py -q` → 실패 확인.
- [ ] **단계 3: 구현.** 위 "review 한 차례"대로 `graph.py`를 고친다. `response()`에서 규칙 4 반려(1105~1114행)와 자동 검색·plan·답 점검 블록(1134~1199행)을 없애고, 받은 제출은 `{"draft","draft_text","not_found","submit_id","final"}`만 돌려준다. `plan`+`submit_answer` 함께 받기(1071~1082행)와 규칙 3은 그대로 둔다.
- [ ] **단계 4:** 새 시험 통과를 확인한다.
- [ ] **단계 5: 기존 시험 고치기.** `uv run pytest -m "slow or not slow" tests/features/qa tests/test_qa_api.py tests/test_qa_llm.py -q`. 실패하는 시험은 아래 기준으로만 고친다:
  - 모델 호출 순서(`qa_coverage`가 `qa_verify` 앞), `check_*` 단계, 옛 `outcome`, 되돌림 횟수를 기대하는 시험은 새 규칙의 기대값으로 바꾼다.
  - 시험이 지키던 동작이 설계에 남아 있으면(예: 자동 검색 조건, direct 모드 검색 요약, 근거 없는 답 받기, 앞 판정 재사용) 시험을 지우지 말고 기대값만 고친다. 설계가 없앤 동작(사유별 따로 되돌림, 다시 낸 답의 관문 생략)만 시험을 지우거나 새 시험으로 대신한다. 지운 시험과 이유는 커밋 메시지에 적는다.
- [ ] **단계 6:** `uv run pytest`(기본 묶음) 통과. 이 작업과 무관하게 master에서도 실패하는 시험이 있으면 master에서 같은 실패를 확인해 커밋 메시지에 적는다.
- [ ] **단계 7:** 커밋 `feat: 제출 뒤 점검과 근거 확인을 답 검토 노드로 합침`

### 작업 4: 실행 과정 화면

**Files:**
- Modify: `web/src/qa-process.tsx`
- Test: `tests/features/qa/test_browser.py`(브라우저 시험, `MAILMGR_TEST_BROWSER=1`)

**Interfaces:**
- Consumes: 작업 3의 사건 `draft{outcome:"review", reasons:[…]}`, 단계 이름 `review`.

- [ ] **단계 1:** `STAGES`에 `review: '답 검토 중'`을 더한다(`verify` 이름은 옛 기록용으로 남긴다). `QaEvent`에 `reasons?: {kind: string; count?: number; missing?: string[]; removed_count?: number}[]`.
- [ ] **단계 2:** `outcome === 'review'`이면 되돌림 줄 하나에 사유를 순서대로 보인다: `forced_search` → `REASONS.forced_search`, `unsourced` → `출처 없는 문장 N개`, `plan` → `하위 질문 목록에 남은 항목 N개`와 목록, `verify` → `근거 확인 뒤 다시 쓰기 · 뺀 단위 N개`, `coverage` → `빠진 항목 N개`와 목록. 사유는 " · "로 잇고 목록은 지금처럼 `<ul>`. 옛 `outcome` 분기는 그대로 둔다.
- [ ] **단계 3:** 브라우저 시험에 두 경우를 더하거나 고친다: (a) 사유 셋이 든 `review` 사건이 한 되돌림 줄에 셋 다 보인다, (b) 옛 `outcome:"coverage"` 사건이 지금처럼 보인다.
- [ ] **단계 4:** `cd web && npm run lint && npm run typecheck && npm run build`, 이어 `MAILMGR_TEST_BROWSER=1 uv run pytest -n 0 -m "slow or not slow" tests/features/qa/test_browser.py -q` 통과.
- [ ] **단계 5:** 커밋 `feat: 실행 과정에 답 검토 사유 묶음 표시`

### 작업 5: 마무리 검증과 문서 동기화

**Files:**
- Modify: `docs/ARCHITECTURE.md`(질문 에이전트 흐름의 점검·근거 확인 설명), `overview/` 해당 부분(실제 코드 → ARCHITECTURE → overview 순서), 이 계획의 단계 표시와 `status`

- [ ] **단계 1:** `uv run ruff check . && uv run ruff format --check . && uv run lint-imports && uv run mypy`, `cd web && npm run lint && npm run typecheck`.
- [ ] **단계 2:** `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`.
- [ ] **단계 3:** ARCHITECTURE·개요서에서 "점검마다 한 번 되돌림"·"근거 확인 노드" 설명을 답 검토 한 단계로 고친다. 개요서는 `overview/OVERVIEW_GUIDE.md`를 따른다.
- [ ] **단계 4:** `graphify update .`, `git diff --stat`으로 시크릿·불필요한 파일이 없는지 확인.
- [ ] **단계 5:** 커밋 `docs: 답 검토 합치기 구조 문서 동기화`

### 작업 6: 측정 (조정자 담당, 워커 범위 밖)

- [ ] 측정 저장소 v1.2.0 사본에서 개발 세트 3회(`qa eval --repeat 3`, nvidia 연결)를 이 브랜치로 돌린다.
- [ ] 같은 master의 직전 실행을 기준으로 `qa track --base … --new …`.
- [ ] 결과 표: 판정 정확 합(3회 평균), 기대 정답·늘 틀림·흔들림, 흔들림 밖 얻음·잃음, 턴 시간 중앙값·p90, 메인 호출 수 중앙값, `review` 되돌림 횟수 분포.
- [ ] 채택 기준(설계): 판정 정확 합이 기준 대비 1 이내로 떨어지지 않고, 턴 시간 중앙값과 메인 호출 수가 준다. 못 미치면 사용자에게 보고하고 병합하지 않는다.
