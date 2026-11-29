---
type: Execution Plan
title: 서브 에이전트 동시 실행
description: 외부 모델에서 한 응답의 근거 찾기·읽기 탐색 호출을 최대 3개 동시에 실행하고, 근거 번호를 호출 순서로 결정적으로 매기며, nvidia 개발 세트로 채택을 정한다
status: completed
last_updated: 2026-11-29
---

# 서브 에이전트 동시 실행 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 메인이 한 응답에 함께 부른 `semantic_search`·`explore`를 외부 모델일 때 최대 3개 동시에 실행하고, 여러 가지를 묻는 질문에서 하위 질문마다 서브 에이전트를 맡기도록 메인을 안내한다.

**Architecture:** 동시 호출마다 임시 장부(`Ledger.child()`)를 주고 `ThreadPoolExecutor`(`contextvars.copy_context()`로 문맥 복사)에서 서브 에이전트를 돌린 뒤, 호출 순서대로 메인 장부에 옮기며(`Ledger.absorb`) 번호를 매기고 결과 글을 만든다. 켜는 판정은 조립 계층(`app/qa.py`)이 Ollama 여부로 하고 `QaRunner` → `run` → `build_graph`에 `parallel: bool`로 넘긴다. 꺼지면 지금 코드 경로를 그대로 탄다.

**Tech Stack:** Python 3.12, LangGraph `StateGraph`, `concurrent.futures`, `contextvars`, pydantic 설정 모델, React(설정 화면).

**Spec:** [질문 탭 설계 — 서브 에이전트 동시 실행](../design-docs/agent-qa-design.md#서브-에이전트-동시-실행-2026-11-29-사용자-결정)

## Global Constraints

- 동시 실행 수: 한 응답에서 서브 에이전트 호출(`semantic_search`·`explore`) **최대 3개**. 한 응답의 실행 호출 수(앞에서부터 3개)는 바꾸지 않는다.
- 로컬 판정: **Ollama만 로컬** — 기존 `app/qa.py`의 `is_local_qa_endpoint`를 그대로 쓴다. 로컬 프록시·사내 게이트웨이·Anthropic·Gemini·CLI는 외부.
- 설정: `qa.parallel_subagents`: `"auto"`(기본, 측정 뒤 `"off"`로 바꿈) | `"off"`. `auto`는 `qa_main`·`qa_semantic_search`·`qa_explore` 세 단계의 연결이 모두 외부일 때만 켠다. 턴 시작 때 한 번 판정한다.
- 꺼져 있으면 프롬프트·도구 설명·실행 순서·`steps`·`trace` 모양이 지금과 같다.
- `features/qa`는 `app`·다른 기능 모듈을 import하지 않는다(`uv run lint-imports`).
- 자동 시험은 가짜 LLM·로컬 모델만. 외부 연결은 Task 7 측정에서만(사용자 승인).
- 문서·커밋 메시지·보고는 한국어. 코드 변경 뒤 `graphify update .`.

## Review Focus

1. **서브 에이전트가 끝나는 순서가 바뀜** → 같은 응답이면 근거 번호·도구 결과 글이 같다. (Task 3 `test_batch_numbers_follow_call_order_not_finish_order`)
2. **동시 호출 중 하나가 예외·시간 초과** → 그 호출만 실패 글, 나머지 결과는 그대로, 메시지 쌍(`ToolMessage` id)이 맞는다. (Task 3 `test_batch_one_failure_keeps_others`)
3. **동시 실행 중 중지 요청** → 모든 작업이 끝난 뒤 `InterruptedError`가 올라가고, 끝나지 않은 작업을 버린 채 장부를 고치지 않는다. 작업 스레드에서도 `question_cancelled`가 보인다. (Task 3 `test_batch_cancel_propagates_after_all_workers`)
4. **두 호출이 동시에 다시 검색을 요청** → 턴 전체 2회를 넘지 않는다. (Task 1 `test_child_research_shares_turn_limit_across_threads`)
5. **같은 응답 안에 조건이 같은 호출 둘** → 둘째는 실행하지 않고 첫째의 번호를 알린다. (Task 3 `test_batch_same_response_duplicate_not_run`)

---

### Task 1: 장부 나누기와 합치기

**Files:**
- Modify: `src/mailmgr/features/qa/domain/ledger.py`
- Test: `tests/features/qa/test_ledger.py`

**Interfaces:**
- Produces:
  - `Ledger.child() -> Ledger` — 빈 임시 장부. 다시 검색 예약(`use_research`)과 `research_used` 읽기는 부모에게 위임한다(부모의 `threading.Lock`으로 감쌈).
  - `Ledger.absorb(child: Ledger) -> LedgerMap` — 자식의 근거를 번호 순서대로 부모에 옮긴다. `chunk`는 `add_chunk`의 같은 조각 규칙으로 기존 번호를 재사용, 그 밖의 종류는 `dataclasses.replace(e, number=새 번호)`로 넣는다(`calculation.sources`도 변환). 이미지·`searched`·본 메일(`_observed_mails`)도 옮긴다.
  - `@dataclass(frozen=True) class LedgerMap: evidence: Mapping[int, int]; images: Mapping[int, int]` — 자식 번호 → 부모 번호. 결과 번호 바꾸기(`tuple(m.evidence[n] for n in result.evidence)`)는 Task 3이 한다(도메인이 `ports`의 `EvidenceResult`를 모르게).

- [x] **Step 1: 실패하는 시험 작성**

```python
def test_absorb_renumbers_in_child_order_and_reuses_chunks():
    main = Ledger()
    seen = main.add_chunk(1, "본문 A", header={"subject": "가"})          # 1
    a, b = main.child(), main.child()
    a.add_chunk(1, "본문 A", header={"subject": "가"})                     # a의 1 = 메인의 1
    a_new = a.add_passage(2, "납품일은 11월 20일입니다", "납품일은 11월 20일입니다")
    b_img = b.add_image(3, "h" * 64, "그래프")
    b_meta = b.add_meta(3, {"subject": "다"})
    ma = main.absorb(a)
    mb = main.absorb(b)
    assert ma.evidence == {1: seen, a_new: 2}
    assert mb.evidence == {b_meta: 3} and mb.images == {b_img: 1}
    assert main.get(2).text == "납품일은 11월 20일입니다" and main.get(3).kind == "meta"


def test_absorb_carries_searched_and_observed_mails():
    main = Ledger(); child = main.child()
    child.record_search({"tool": "semantic_search", "query": "q"}); child.observe_mails([7])
    main.absorb(child)
    assert main.searched == [{"tool": "semantic_search", "query": "q"}] and 7 in main.mail_ids


def test_child_research_shares_turn_limit_across_threads():
    main = Ledger(); kids = [main.child() for _ in range(3)]
    with ThreadPoolExecutor(3) as pool:
        got = list(pool.map(lambda k: [k.use_research() for _ in range(2)], kids))
    assert sum(x for row in got for x in row) == MAX_RESEARCH == main.research_used
    assert all(k.research_used == MAX_RESEARCH for k in kids)
```

- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_ledger.py -k "absorb or child" -v` → FAIL (`AttributeError: child`)
- [x] **Step 3: 구현** — `Ledger.__init__`에 `self._parent: Ledger | None = None`, `self._research_lock = Lock()`. `research_used`를 부모가 있으면 부모 값을 돌려주는 속성으로 바꾸고(기존 대입 `self.research_used = 0`은 내부 필드로), `use_research`는 루트 장부의 잠금 안에서 예약한다.
- [x] **Step 4: 통과 확인** — 같은 명령 → PASS. `uv run pytest tests/features/qa/test_ledger.py` 전체 PASS.
- [x] **Step 5: 커밋** — `feat: 질문 장부의 임시 장부 나누기와 순서대로 합치기`

### Task 2: 설정 `qa.parallel_subagents`

**Files:**
- Modify: `src/mailmgr/core/config/models.py:104-107` (`QaDocument`), `src/mailmgr/features/qa/settings.py`, `src/mailmgr/app/qa_api.py:293-300`, `web/src/agent-settings.tsx`
- Test: `tests/features/qa/test_settings.py`, `tests/test_qa_api.py`

**Interfaces:**
- Produces: `ParallelMode = Literal["auto", "off"]`(settings.py), `Limits.parallel_subagents: ParallelMode = "auto"`, `QaDocument.parallel_subagents: Literal["auto","off"] = "auto"`. `save_limits(..., preserve_mode=...)`는 `evidence_mode`처럼 `preserve_parallel: bool = False`를 더 받는다. API 응답 `limits.parallel_subagents`.

- [x] **Step 1: 실패하는 시험** — `test_parallel_subagents_default_auto_and_roundtrip`(빈 설정 → `"auto"`, `"off"` 저장 후 읽기 `"off"`), `test_limits_put_without_parallel_keeps_saved_value`(`PUT /qa/settings/limits`에 `parallel_subagents`가 없으면 저장된 `"off"` 유지, 있으면 바꿈), `test_parallel_subagents_rejects_unknown`(`"on"` → 422).
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_settings.py tests/test_qa_api.py -k parallel -v` → FAIL
- [x] **Step 3: 구현** — 모델·`Limits`·`load_limits`·`save_limits`·API(`preserve_parallel="parallel_subagents" not in value.model_fields_set`). 화면: 근거 방식 선택 옆에 "서브 에이전트 동시 실행" 선택(`자동(외부 모델일 때)`·`끔`), 설명 한 줄 "Ollama로 돌 때는 켜지지 않습니다". PUT 본문에 함께 보낸다.
- [x] **Step 4: 통과 확인** — 같은 명령 PASS, `cd web && npm run lint && npm run typecheck` PASS.
- [x] **Step 5: 커밋** — `feat: 서브 에이전트 동시 실행 설정`

### Task 3: 실행기의 동시 실행 묶음

**Files:**
- Modify: `src/mailmgr/features/qa/tools.py` (`Executor`, 835-1040의 `execute`를 준비·실행·마무리로 나눔)
- Test: `tests/features/qa/test_parallel_tools.py`(새 파일), `tests/features/qa/fakes.py`

**Interfaces:**
- Consumes: Task 1의 `Ledger.child()`, `Ledger.absorb()`, `LedgerMap`.
- Produces:
  - `SUBAGENT_TOOLS = frozenset({"semantic_search", "explore"})`, `MAX_PARALLEL = 3` (tools.py)
  - `Executor(..., parallel: bool = False)`
  - `@dataclass(frozen=True) class CallOutcome: text: str; search_summary: str | None; status: Literal["done", "failed"]; started: float; ended: float`
  - `Executor.execute_batch(calls: Sequence[ToolCall]) -> list[CallOutcome]` — 결과는 `calls` 순서. `parallel`이 거짓이거나 서브 에이전트 호출이 2개 미만이면 지금 `execute`를 차례로 부른 것과 같은 결과.
  - 시험 가짜: `fakes.RoutedLlm(routes: Mapping[str, list], fallback: list)` — 단계와 입력 메시지에 든 검색어(`question`/`요청:` 글)로 응답 큐를 고른다(잠금 포함). `fakes.RoutedSearch(outcomes: Mapping[str, SearchOutcome])` — 검색어별 결과.

동작(설계 "실행" 그대로):
1. 호출 순서대로 인자 검사·기간 풀기·같은 조건 막기를 한다. 같은 응답의 앞 호출과 조건이 같으면 실행하지 않고 `"같은 응답의 앞 호출과 같은 조건입니다. 그 결과의 근거 번호를 쓰세요."`를 돌려준다(번호는 앞 호출이 끝난 뒤 채움, `steps`에 `repeated: true`).
2. 서브 에이전트 호출은 `ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="qa-sub")`에 `contextvars.copy_context().run`으로 제출한다. 각 작업은 자기 `child` 장부로 `semantic_search`/`explore`를 부르고 `EvidenceResult`를 돌려준다(글을 만들지 않는다).
3. 그동안 나머지 호출은 메인 스레드에서 차례로 지금 `execute`로 실행한다(메인 장부에 바로 등록).
4. 모든 작업이 끝나기를 기다린다(`wait`, 버리지 않음). 그다음 서브 에이전트 호출을 **호출 순서대로** `absorb`하고, 번호를 바꾼 결과로 지금의 `_evidence`·`_search_summary`로 글을 만들고 `_previous_calls`·`steps`를 기록한다.
5. 작업의 예외: `InterruptedError`는 다른 작업이 끝난 뒤 다시 올린다(그 묶음의 장부는 합치지 않는다). `TimeoutError`이고 남은 시간이 0이면 `bounded("실행 시간 한도에 도달했습니다")`. 그 밖의 예외는 그 호출만 `bounded("도구 실행에 실패했습니다")`, `status="failed"`.
6. 동시에 돈 호출의 `steps`에 `parallel=True`, `started_s`·`ended_s`(턴 시작부터, 소수 셋째 자리). 순서는 호출 순서.

- [x] **Step 1: 실패하는 시험** (`tests/features/qa/test_parallel_tools.py`)
  - `test_batch_runs_subagents_concurrently` — 두 검색 작업이 `threading.Barrier(2, timeout=5)`를 함께 넘어야 끝나게 한 가짜로 `execute_batch` 성공(차례로 돌면 시간 초과).
  - `test_batch_numbers_follow_call_order_not_finish_order` — 첫 검색이 `Event`로 둘째가 끝난 뒤에 끝나게 해도 결과 글의 번호가 `[1]`(첫 호출)·`[2]`(둘째)이고, `parallel=False`로 차례로 돌린 결과 글과 같다.
  - `test_batch_one_failure_keeps_others` — 둘째 작업 LLM이 `RuntimeError` → 둘째 `status="failed"`·실패 글, 첫째·셋째 정상.
  - `test_batch_cancel_propagates_after_all_workers` — 작업 중 `check_cancel`이 `InterruptedError` → `execute_batch`가 다른 작업 종료 후 `InterruptedError`, 메인 장부 번호 수 변화 없음. 작업 스레드 안에서 `runner.question_cancelled.get()`과 `core.llm.gateway._evaluation_thread.get()`이 바깥 스레드에서 설정한 값과 같다(중지 신호·429 대기 시간이 질문 스레드에 붙게).
  - `test_batch_same_response_duplicate_not_run` — 같은 `query`의 `semantic_search` 둘 → 검색 포트 호출 1회, 둘째 글에 "같은 응답의 앞 호출과 같은 조건".
  - `test_batch_mixed_tools_numbers_main_first` — `[semantic_search, list_mails, semantic_search]` → `list_mails` 조회 근거가 먼저 번호를 받고 두 검색이 호출 순서로 뒤를 잇는다. 결과 목록은 호출 순서.
  - `test_batch_steps_mark_parallel` — 두 검색 `steps`에 `parallel`·`started_s`·`ended_s`, `list_mails` 단계에는 없음.
  - `test_batch_sequential_when_off` — `parallel=False`면 `steps`·글이 `execute`를 차례로 부른 것과 같고 `parallel` 키가 없다.
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_parallel_tools.py -v` → FAIL (`execute_batch` 없음)
- [x] **Step 3: 구현** — `execute`의 본문을 `_prepare(call) -> _Prepared | str`(검사·기간·같은 조건 키), `_subagent(prepared, ledger) -> EvidenceResult`, `_finish(prepared, result, first_number, started) -> str`로 나누고 `execute`는 이 셋을 차례로 부르게 한다(기존 동작 그대로). `execute_batch`는 위 1~6.
- [x] **Step 4: 통과 확인** — `uv run pytest tests/features/qa/test_parallel_tools.py tests/features/qa/test_tools.py tests/features/qa/test_agent_tools.py tests/features/qa/test_trace_numbers.py -v` → PASS
- [x] **Step 5: 커밋** — `feat: 서브 에이전트 호출을 묶어 동시에 실행`

### Task 4: 그래프·프롬프트 연결

**Files:**
- Modify: `src/mailmgr/features/qa/graph.py` (`build_graph`·`run`·`tools` 노드 577-606·`direct` 줄이기 392-398), Create: `src/mailmgr/prompts/qa_main.parallel.md`
- Test: `tests/features/qa/test_graph.py`

**Interfaces:**
- Consumes: Task 3 `Executor(parallel=...)`, `execute_batch`, `CallOutcome`.
- Produces: `build_graph(..., parallel: bool = False)`, `run(..., parallel: bool = False)`.

- [x] **Step 1: 실패하는 시험**
  - `test_parallel_two_searches_end_to_end` — 메인 첫 응답이 `semantic_search(query="납품")`·`semantic_search(query="단가")`(`RoutedLlm`·`RoutedSearch`), `parallel=True`: 두 `ToolMessage`가 호출 순서·id로 붙고, 최종 답이 두 근거를 인용, `result.main_calls == 2`.
  - `test_parallel_prompt_addendum_only_when_on` — `parallel=True`면 시스템 메시지 끝에 `qa_main.parallel.md` 글, `False`면 지금 시스템 메시지와 글자까지 같다.
  - `test_parallel_off_matches_today` — 위 첫 시험의 응답으로 `parallel=False`: 도구가 차례로 실행되고 `steps`에 `parallel` 키가 없다.
  - `test_parallel_direct_keeps_latest_two_responses` — `evidence_mode="direct"`, 첫 응답에 검색 둘·둘째 응답에 검색 하나·셋째 응답에서 줄이기: 첫 응답의 두 결과는 함께 남고(최근 두 응답), 넷째 응답에 검색이 더 오면 첫 응답 두 결과가 함께 한 줄로 줄어든다.
  - `test_parallel_emits_tool_start_for_all_before_end` — 이벤트 순서: 두 `tool_start`가 어떤 `tool_end`보다 먼저.
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/qa/test_graph.py -k parallel -v` → FAIL
- [x] **Step 3: 구현** — `tools` 노드: `executor.parallel`이고 pending의 서브 에이전트 호출이 2개 이상이면 모든 호출에 `tool_start` → `execute_batch` → 호출 순서대로 `tool_end`·`trace`·`ToolMessage`·`search_summaries`. 아니면 지금 반복문 그대로. `direct` 줄이기는 `search_summaries`를 응답(메시지 묶음) 단위로 세도록 같은 응답의 결과 인덱스를 묶는다. 프롬프트 파일 글은 설계의 "프롬프트" 단락 문구 그대로. `prompt_chars`에 더한다.
- [x] **Step 4: 통과 확인** — `uv run pytest tests/features/qa -v` → PASS
- [x] **Step 5: 커밋** — `feat: 메인 그래프에서 서브 에이전트 동시 실행과 하위 질문 안내`

### Task 5: 켜는 판정과 실행 연결

**Files:**
- Modify: `src/mailmgr/app/qa.py` (판정 함수, 84의 `QaRunner(...)`), `src/mailmgr/features/qa/runner.py` (`QaRunner.__init__`, 262-275와 414 부근의 `run(...)` 두 곳)
- Test: `tests/test_qa_llm.py`(또는 `app/qa.py` 판정 시험이 있는 곳), `tests/features/qa/test_runner.py`

**Interfaces:**
- Produces:
  - `subagents_external(config: ConfigStore) -> bool` (app/qa.py) — `("qa_main", "qa_semantic_search", "qa_explore")` 각각 `load_stage`→`load_endpoint`가 `is_local_qa_endpoint`가 아니면 참. 단계·연결을 읽지 못하면 거짓.
  - `QaRunner(..., parallel_allowed: Callable[[], bool] = lambda: False)`; 실행마다 `parallel = limits.parallel_subagents == "auto" and self.parallel_allowed()`를 `run(..., parallel=parallel)`에 넘긴다.

- [x] **Step 1: 실패하는 시험**
  - `test_subagents_external_only_when_no_ollama` — 세 단계 모두 nvidia(`https://integrate.api.nvidia.com/v1`) → 참; 하나라도 `ollama`(`http://127.0.0.1:11434/v1`) → 거짓; 로컬 프록시(`name="proxy"`, `http://127.0.0.1:8080/v1`) → 참; `claude_cli` → 참.
  - `test_runner_passes_parallel_flag` — `parallel_allowed=lambda: True`, 설정 `auto` → `run`이 `parallel=True`로 불림; 설정 `off` → `False`; `parallel_allowed=lambda: False` → `False`. (`run`을 monkeypatch로 가로챈다.)
- [x] **Step 2: 실패 확인** — `uv run pytest tests/test_qa_llm.py tests/features/qa/test_runner.py -k "external or parallel" -v` → FAIL
- [x] **Step 3: 구현** — 위 시그니처. `app/qa.py:84`에서 `parallel_allowed=lambda: subagents_external(selected_config)`. `qa eval`이 다른 곳에서 `QaRunner`를 조립하면 그곳에도 같은 인자를 넘긴다(측정이 이 경로를 탄다).
- [x] **Step 4: 통과 확인** — 같은 명령 PASS, `uv run lint-imports` PASS.
- [x] **Step 5: 커밋** — `feat: 외부 모델일 때만 서브 에이전트 동시 실행 켜기`

### Task 6: 문서 동기화와 전체 검증

**Files:**
- Modify: `docs/ARCHITECTURE.md`(질문 탭 실행 흐름), `overview/index.html`(같은 부분, `overview/OVERVIEW_GUIDE.md` 규칙), `docs/design-docs/agent-qa-design.md`(구현 결과로 달라진 점만), `docs/exec-plans/index.md`(이 계획 링크), 이 문서(체크)

- [x] **Step 1: 문서 갱신** — 실제 코드 확인 → ARCHITECTURE → overview 순서.
- [x] **Step 2: 전체 검증** — `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`, `graphify update .` 모두 성공.
- [x] **Step 3: 커밋** — `docs: 서브 에이전트 동시 실행 구조 동기화`

Task 1~6의 구현과 로컬 검증을 마쳤다.

### Task 7: nvidia 개발 세트 측정 (사용자 승인된 외부 연결)

**Files:** 측정 폴더만(커밋하지 않음), 결과 요약은 이 문서 "측정 결과" 절에 추가해 커밋.

- [x] **Step 1: 사본 준비** — `C:/Users/jinsu/mailmgr-eval/v1.2.0/data`·`config`를 `C:/Users/jinsu/AppData/Local/Temp/` 아래 사본으로(원본 읽기만). 사본 설정에서 `qa_main`·`qa_semantic_search`·`qa_explore`·`qa_verify`·`qa_coverage`가 nvidia 연결인지 확인하고 `.env`·키 값은 읽거나 출력하지 않는다.
- [x] **Step 2: 여러 가지를 묻는 문항 목록 고정** — `qa_v2_dev.json`(61문항)에서 질문 글이 둘 이상을 묻는 문항 id를 골라 `multi_part.txt`로 저장하고 고른 기준과 목록을 보고서에 적는다.
- [x] **Step 3: 끔 3회** — 사본 설정 `qa.parallel_subagents: off`, 환경 변수 `MAILMGR_CONFIG_DIR=<사본>/config`·`HF_HUB_OFFLINE=1`·`PYTHONUTF8=1`로 `uv run mailmgr qa eval --data-dir <사본>/data --qa-file pst_sample/2026-11-25_v1.2.0/qa_v2_dev.json --repeat 3 --report off.jsonl --endpoints "nvidia:9"`(채점은 기존 측정과 같은 `--judge`).
- [x] **Step 4: 켬 3회** — `auto`로 같은 명령, `--report auto.jsonl`.
- [x] **Step 5: 비교** — `uv run mailmgr qa track --base "off.r*.jsonl" --new "auto.r*.jsonl" --json track.json`. 표: 여러 가지 문항 정답률·걸린 시간, 나머지 문항 정답률, 외부 호출 수 비율, 동시 실행이 일어난 문항 수·응답당 동시 호출 수(`steps.parallel`), 429 대기, 시간 한도 문항, 흔들림 밖 얻음·잃음.
- [x] **Step 6: 채택 판정 보고** — 기준: 여러 가지 문항 정답률 상승 또는 같으면서 시간 감소, 나머지 정답률 하락 없음, 외부 호출 ≤130%. 결과를 사용자에게 보고한다(기본값 `auto` 유지/변경은 사용자 결정).

## 측정 결과

개발 세트 61문항을 끔과 켬 각각 3회 실행했다. 응답과 채점은 NVIDIA였으며 `--judge local --endpoints nvidia:9 --today 2026-09-04T09:00:00+09:00 --at final --seed 1`을 공통으로 썼다. 복합 질문 33개는 서로 독립된 답 항목이 명시된 경우로 골라 사전에 `multi_part.txt`에 고정했다. 첫 문항은 검색 한 번이라 동시 실행 대상이 없었고, `QA-C08-03`에서 실제 동시 실행을 확인했다. 사전 점검은 비교 집계에서 제외했다.

| 지표 | 끔 | 켬 | 켬/끔 |
|---|---:|---:|---:|
| 복합 질문 33개 기대 정답률 | 90.91% (30.00/33) | 85.86% (28.33/33) |  |
| 복합 질문 시간 중앙값 | 29.75초 | 32.36초 |  |
| 복합 질문 시간 평균 | 42.14초 | 41.68초 |  |
| 나머지 28개 기대 정답률 | 89.29% (25.00/28) | 86.90% (24.33/28) |  |
| 전체 61개 기대 정답률 | 90.16% (55.00/61) | 86.34% (52.67/61) |  |
| 전체 판정 정확 | 94.77% (판정 실패 0) | 92.81% (판정 실패 0) |  |
| 요약·정리 점수 | 19/27 합격, 요점 71.40%, 필수 72.78% | 14/27 합격, 요점 66.56%, 필수 70.74% |  |
| NVIDIA 실행 기록 수 (답변 / 채점) | 2,295 (2,234 / 61) | 2,441 (2,374 / 67) | 106.36% |
| NVIDIA 입력 토큰 (답변 / 채점) | 10,523,780 (10,473,160 / 50,620) | 11,748,821 (11,697,819 / 51,002) | 111.64% |
| 동시 실행 문항 (고유 번호 / 반복 포함) | 0개, 0건 | 19개, 28건 |  |
| 응답당 동시 호출 수 | 0개 575응답, 1개 0응답, 2개 0응답, 3개 0응답 | 0개 554응답, 1개 1응답, 2개 26응답, 3개 4응답 |  |
| HTTP 429 발생·대기 | 0회 / 0.00초 | 0회 / 0.00초 |  |
| 시간 한도 도달 | 0건 | 0건 |  |

흔들림 밖 얻음 0개 · 없음

흔들림 밖 잃음 6개 · QA-P02-03 3/3→2/3, QA-V11-A08-01 3/3→2/3, QA-V11-AS-10 3/3→2/3, QA-V11-H2-08 3/3→1/3, QA-V11-L-08 3/3→2/3, QA-V12-P-03 3/3→2/3

- 복합 질문 정확도 상승 또는 동률에서 평균 시간 감소 — **미충족**
- 나머지 질문 정확도 하락 없음 — **미충족**
- 외부 호출이 끔의 130% 이내 — **충족**

기대 정답률은 `qa track` 문항별 기대 정답을 사용했다. 판정 수는 복합 질문에서 양쪽 모두 99/99, 나머지 질문에서 양쪽 모두 84/84였다. 복합 질문 시간은 99건의 답변 시간이며 채점 시간은 제외했다. 동시 실행 문항은 같은 응답에 `steps.parallel` 표시가 두 개 이상인 경우로 셌다. 두 평가 실행의 종료 코드는 모두 0이며, 문항 실행 실패와 판정 실패는 없었다. 원본 보고서와 분류 기준·전체 목록은 저장소 밖 측정 폴더의 `result.md`에 있다.

**결정(2026-11-29 사용자)**: 기능은 병합하고 기본값을 `off`로 바꾼다. 잃은 문항 분석과 근거는 [설계의 측정 결과와 기본값](../design-docs/agent-qa-design.md#측정-결과와-기본값-2026-11-29-사용자-결정)에 있다.
