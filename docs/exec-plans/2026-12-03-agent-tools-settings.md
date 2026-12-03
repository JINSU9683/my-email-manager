---
type: Execution Plan
title: 에이전트 도구·스킬 설정 구현
description: 에이전트별 도구 목록 한 파일, 설정 저장·적용, 도구 목록 API, 설정 → 도구 탭과 설명·인자 팝업
status: completed
---

# 에이전트 도구·스킬 설정 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 설정 → 도구 탭에서 에이전트별 도구·스킬을 보고, 설명·인자를 팝업으로 확인하고, 켜고 끈다.

**Architecture:** `features/qa/agents.py`가 에이전트별 도구 이름·묶음·필수 표시를 갖는 유일한 목록이다(다른 모듈을 import하지 않는다). `tools.py`·`explore.py`가 이 목록 순서로 도구 정의를 늘어놓고, `Deps`에 실린 꺼진 이름을 빼서 모델에 보낸다. 설정은 `settings.yaml`의 `qa.agents`, 화면 목록은 `features/qa/tool_catalog.py`가 만들어 `app/qa_api.py`가 낸다.

**Tech Stack:** Python 3.12·pydantic·FastAPI, React·TypeScript(`web/`), pytest·Playwright.

**Spec:** [에이전트 도구·스킬 설정](../design-docs/agent-tools-settings-design.md)

## Global Constraints

- 모두 켠 설정에서 메인·읽기·탐색이 모델에 보내는 도구 목록·순서·설명이 지금과 같다.
- 필수: `qa_main`의 `submit_answer`, `qa_explore`의 `report`. 끌 수 없다(API 422).
- `read_skill`은 켜진 스킬이 있을 때 자동으로 들어가며 켜고 끄지 않는다. `recall`은 근거 방식 `direct`일 때만 쓰이고 켜고 끌 수 있다.
- 설정 모양: `qa.agents.<단계>.disabled_tools: [..]`, `qa.agents.qa_main.disabled_skills: [..]`. 꺼진 이름만 저장, 새 도구는 켜짐.
- 묶음 이름: `builtin`(화면 "기본 도구"), `custom`(화면 "커스텀 도구").
- 화면 하위 탭 순서: "일반 · LLM 단계 · 에이전트 · 도구". 사용자에게 보이는 글은 한국어.
- 고칠 때마다 `uv run pytest`, 병합 전 `slow and not timing`·`timing -n 0`. lint·mypy·`npm run lint`·`typecheck`·`build`.

## Review Focus

- 코드에서 빠진 도구 이름이 설정에 남아 있음 → 실행에서는 무시하고 저장값은 남긴다(Task 2 시험).
- 실행 한도 저장(`PUT /api/qa/settings/limits`) 뒤 → 도구 설정이 그대로다. 반대도 같다(Task 2 시험).
- 이전 턴에 읽은 스킬을 끈 뒤 이어 묻기·압축 → 꺼진 스킬 본문을 다시 넣지 않고 오류도 없다(Task 3 시험).
- 모델이 꺼진 도구(프롬프트에 이름이 남은)를 부름 → 기존 "없는 도구" 거절로 턴이 계속된다(Task 3 시험).
- 근거 방식 `direct`에서 `semantic_search`를 끔 → 원문 반환판 `semantic_search`도 빠진다(Task 3 시험).

---

### Task 1: 에이전트별 도구 목록 한 파일

**Files:**
- Create: `src/mailmgr/features/qa/agents.py`
- Modify: `src/mailmgr/features/qa/tools.py:150-325` (`MAIN_TOOLS`·`DIRECT_TOOLS`를 목록 순서로), `src/mailmgr/features/qa/explore.py:146` (`EXPLORE_TOOLS`)
- Test: `tests/features/qa/test_tool_settings.py`

**Interfaces:**
- Produces:
  - `ToolEntry(name: str, group: Literal["builtin","custom"] = "builtin", required: bool = False, note: str | None = None)` (frozen)
  - `AgentEntry(stage: str, label: str, tools: tuple[ToolEntry, ...], skills: bool = False, note: str | None = None)` (frozen), 속성 `names -> tuple[str, ...]`, `required -> frozenset[str]`
  - `MAIN`, `EXPLORE`, `SEMANTIC_SEARCH: AgentEntry`, `AGENTS = (MAIN, EXPLORE, SEMANTIC_SEARCH)`, `agent(stage: str) -> AgentEntry` (모르면 `KeyError`)
  - 상수 `AUTO_TOOLS = frozenset({"read_skill"})`, `DIRECT_ONLY = frozenset({"recall"})`
  - `tools.main_specs(evidence_mode: EvidenceMode, skills: Sequence[Skill], off: frozenset[str] = frozenset()) -> tuple[ToolSpec, ...]`
  - `explore.explore_specs(off: frozenset[str] = frozenset()) -> tuple[ToolSpec, ...]`

- [ ] **Step 1: 지금 순서를 고정하는 시험 작성** — `test_tool_lists_match_before_change`: `[s.name for s in MAIN_TOOLS] == ["semantic_search","explore","list_mails","find_people","thread_status","sh","find_attachment","ask_image","list_unreplied","plan","calculate","submit_answer"]`(실제 현재 순서를 먼저 출력해 그대로 적는다), `DIRECT_TOOLS` 이름 = 위에서 `submit_answer` 앞에 `recall`, 첫 항목의 설명이 원문 반환판, `EXPLORE_TOOLS` 이름 = `["sh","ask_image","find_attachment","report"]`, `main_specs("grader", (), frozenset()) == MAIN_TOOLS`, 스킬이 있을 때 `read_skill`이 `submit_answer` 바로 앞. `MAIN.names`에는 `recall`·`read_skill`까지 포함, `MAIN.required == {"submit_answer"}`, `EXPLORE.required == {"report"}`, `SEMANTIC_SEARCH.tools == ()`.
- [ ] **Step 2: 실행해 실패 확인** — `uv run pytest -m "slow or not slow" tests/features/qa/test_tool_settings.py -n 0` → `agents` import 실패.
- [ ] **Step 3: `agents.py` 작성, `tools.py`·`explore.py`가 목록 순서로 정의를 늘어놓게 바꿈** — 이름→정의 사전에서 `MAIN.names` 순서로 뽑는다. `DIRECT_TOOLS`는 `semantic_search`를 `DIRECT_SEARCH`로 바꿔 끼우고 `recall` 포함. `main_specs`가 `off`(필수·자동 제외)를 빼고 켜진 스킬이 있으면 `read_skill_spec(skills)`을 끼운다. `Executor.__init__`은 `main_specs(evidence_mode, deps.skills)`를 쓴다(이 Task에서는 `off` 없이).
- [ ] **Step 4: 시험 통과와 기존 질문 시험 확인** — `uv run pytest tests/features/qa` PASS.
- [ ] **Step 5: 커밋** — `refactor: 에이전트별 도구 목록을 agents.py 한 곳으로`

### Task 2: 설정 저장과 읽기

**Files:**
- Modify: `src/mailmgr/core/config/models.py:113` (`QaDocument`), `src/mailmgr/features/qa/settings.py:89-130`, `src/mailmgr/app/qa_api.py:325-338`
- Test: `tests/features/qa/test_tool_settings.py`

**Interfaces:**
- Consumes: `agents.agent`, `AgentEntry.required`
- Produces:
  - `AgentToolsDocument(ConfigModel)`: `disabled_tools: list[str] = []`, `disabled_skills: list[str] = []`; `QaDocument.agents: dict[str, AgentToolsDocument] = {}`
  - `settings.ToolChoice(tools_off: Mapping[str, frozenset[str]], skills_off: frozenset[str])` (frozen), `ToolChoice.empty() `
  - `settings.load_tool_choice(config: ConfigStore) -> ToolChoice`
  - `settings.save_agent_tools(config: ConfigStore, stage: str, disabled_tools: Sequence[str], disabled_skills: Sequence[str]) -> None` — 필수 이름이 있으면 `ValueError`

- [ ] **Step 1: 시험 작성** — `test_tool_choice_round_trip`(저장 후 읽기 같음, 중복 이름 한 번), `test_limits_save_keeps_agents`와 `test_agent_save_keeps_limits`(서로 덮지 않음), `test_unknown_tool_name_kept`(코드에 없는 이름을 저장해도 오류 없이 남고 읽을 때도 남는다), `test_required_tool_rejected`(`save_agent_tools(..., "qa_main", ["submit_answer"], [])` → `ValueError`), `test_load_limits_ignores_agents`(`Limits`에 `agents`가 없다).
- [ ] **Step 2: 실행해 실패 확인.**
- [ ] **Step 3: 구현** — `load_limits`는 `model_dump(exclude={"agents"})`, `save_limits`는 이전 `agents`를 늘 보존, 실행 한도 API는 `Limits(**value.model_dump(exclude={"agents"}))`.
- [ ] **Step 4: 시험 통과** — `uv run pytest tests/features/qa/test_tool_settings.py tests/features/qa/test_settings.py tests/features/qa/test_limits.py` PASS.
- [ ] **Step 5: 커밋** — `feat: 에이전트별 꺼진 도구·스킬 설정 저장`

### Task 3: 질문 실행에 적용과 기록

**Files:**
- Modify: `src/mailmgr/features/qa/ports.py:465` (`Deps`), `src/mailmgr/features/qa/tools.py:576-583` (`Executor`), `src/mailmgr/features/qa/explore.py:718-720` (`next_turn`), `src/mailmgr/features/qa/graph.py:1541` (`process`), `src/mailmgr/app/qa.py:79-97`
- Test: `tests/features/qa/test_tool_settings.py`

**Interfaces:**
- Consumes: `main_specs`, `explore_specs`, `load_tool_choice`, `ToolChoice`
- Produces: `Deps.tools: ToolChoice = ToolChoice.empty()`. 실행 과정 `process["disabled"] = {"qa_main": [...], "qa_explore": [...], "skills": [...]}` — 무엇이든 꺼져 있을 때만, 이름 정렬.

- [ ] **Step 1: 시험 작성** (가짜 대역은 `tests/features/qa/fakes.py`의 `setup()`·`tool()`)
  - `test_main_drops_disabled_tool`: `tools_off={"qa_main": {"list_unreplied"}}`로 한 턴 → 첫 메인 호출 도구 이름에 `list_unreplied` 없음, 읽기·탐색 호출 도구에는 `sh` 있음(메인에서 `sh`를 꺼도 읽기·탐색은 그대로인 경우도 한 줄).
  - `test_required_never_dropped`: `tools_off`에 `submit_answer`가 있어도 목록에 있다.
  - `test_direct_mode_drops_search_variant`: `direct`에서 `semantic_search`를 끄면 원문 반환판도 없다.
  - `test_disabled_tool_call_is_rejected_and_turn_continues`: 모델이 꺼진 도구를 부른 뒤 `submit_answer` → 답이 조립되고 거절 안내가 도구 결과로 간다.
  - `test_all_skills_off_removes_read_skill_and_catalog`: 시스템 추가분에 "스킬 목록" 없음, 도구에 `read_skill` 없음.
  - `test_reinject_skips_disabled_skill`: 이전 턴 기록에 읽은 스킬 이름이 있고 지금은 꺼짐 → 압축·이어 묻기에서 본문을 넣지 않고 예외 없음.
  - `test_process_records_disabled_only_when_set`: 꺼진 것 없으면 `"disabled"` 키 없음, 있으면 정렬된 이름.
- [ ] **Step 2: 실행해 실패 확인.**
- [ ] **Step 3: 구현** — `app/qa.py`의 `deps()`가 질문마다 `load_tool_choice`를 읽고 꺼진 스킬을 뺀 `skills`와 `tools`를 `Deps`(작업 스레드용 포함)에 싣는다. `Executor`는 `main_specs(..., deps.tools.tools_off.get("qa_main", frozenset()))`, `next_turn`은 `explore_specs(deps.tools.tools_off.get("qa_explore", frozenset()))`(마지막 단계는 지금처럼 `REPORT`만).
- [ ] **Step 4: 시험 통과와 질문 시험 전체** — `uv run pytest tests/features/qa` PASS.
- [ ] **Step 5: 커밋** — `feat: 꺼진 도구·스킬을 질문 실행에서 빼고 실행 과정에 남김`

### Task 4: 도구 목록 API

**Files:**
- Create: `src/mailmgr/features/qa/tool_catalog.py`
- Modify: `src/mailmgr/app/qa_api.py` (라우트 두 개)
- Test: `tests/features/qa/test_tool_settings.py` (API는 `TestClient`, `tests/test_b_screens.py`의 앱 만들기 방식)

**Interfaces:**
- Consumes: `AGENTS`, `main_specs` 재료(이름→정의), `explore` 정의, `load_skills`, `load_tool_choice`, `save_agent_tools`
- Produces:
  - `tool_catalog.catalog(skills: Sequence[Skill], choice: ToolChoice) -> list[dict[str, Any]]` — 에이전트마다 `{stage, label, note, tools: [{name, group, description, parameters, chars, enabled, required, note}], skills: [{name, description, body, origin, enabled}] | None}`. `chars = len(json.dumps(spec.native(), ensure_ascii=False))`. `read_skill`의 `parameters`는 지금 스킬 전체 이름으로 만든다.
  - `GET /api/qa/tools` → `{"agents": catalog(...)}`; `PUT /api/qa/tools/{stage}` 본문 `{disabled_tools: list[str], disabled_skills: list[str] = []}` → 같은 응답. 모르는 단계 404, 필수 422.
  - 스킬 `origin`: `"package"` | `"config"` — `Skill`에 출처가 없으면 `load_skills`가 알려 주게 `Skill.origin` 필드를 더한다(기본 `"package"`).

- [ ] **Step 1: 시험 작성** — `test_catalog_lists_agents_in_order`(단계 순서 `qa_main`,`qa_explore`,`qa_semantic_search`, 근거 찾기 `tools == []`·`skills is None`), `test_catalog_marks_required_and_notes`(`submit_answer.required`, `recall.note`·`read_skill.note` 있음), `test_catalog_chars_match_native`, `test_put_tools_round_trip`(끈 뒤 `enabled` 거짓), `test_put_required_422`, `test_put_unknown_stage_404`.
- [ ] **Step 2: 실행해 실패 확인.**
- [ ] **Step 3: 구현.**
- [ ] **Step 4: 시험 통과** — 위 파일과 `tests/features/qa/test_skills.py` PASS.
- [ ] **Step 5: 커밋** — `feat: 에이전트 도구·스킬 목록 API`

### Task 5: 설정 → 도구 탭과 팝업

**Files:**
- Create: `web/src/tool-settings.tsx`
- Modify: `web/src/build.tsx:477` (하위 탭에 '도구'), `web/src/index.css`(필요한 모양만)
- Test: `tests/features/qa/test_tool_settings_browser.py` (옵트인 `MAILMGR_TEST_BROWSER=1`, `tests/test_llm_settings_browser.py`의 서버·브라우저 준비를 따른다)

**Interfaces:**
- Consumes: Task 4 API 응답 모양
- Produces: `ToolSettings()` 컴포넌트

- [ ] **Step 1: 브라우저 시험 작성** — 설정 → 도구 탭에 `role="tablist"`의 에이전트 버튼 셋, 메인에서 `list_unreplied` 스위치(`role="switch"`, 이름 `list_unreplied 켜기`)를 끄면 저장되고 새로 고쳐도 꺼짐, "기본 도구" 묶음 스위치가 `aria-checked="mixed"`, `submit_answer` 스위치는 `disabled`, `list_mails` 이름을 누르면 대화 상자(`role="dialog"`)에 설명과 인자 `period` 행, 찾기 칸에 `unreplied`를 넣으면 그 줄만 남음, 근거 찾기 버튼은 "도구 없이 정해진 순서로 동작".
- [ ] **Step 2: 실행해 실패 확인** — `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 uv run pytest -m "slow or not slow" -n 0 tests/features/qa/test_tool_settings_browser.py`.
- [ ] **Step 3: 구현** — 대화 상자는 `web/src/components/ui/dialog.tsx`를 쓴다. 묶음 스위치는 묶음 안 필수가 아닌 도구 전부를 켜고 끈다. 스위치를 바꾸면 바로 `PUT`. 끈 도구가 있으면 "프롬프트가 이 도구를 언급하면 모델이 부르려다 거절될 수 있습니다" 한 줄. 커스텀 묶음이 비면 "커스텀 도구 없음". 머리 줄에 도구 수·켜짐 수·스킬 수·켜진 도구 설명 글자 수.
- [ ] **Step 4: 시험 통과와 화면 검사** — 브라우저 시험 PASS, `npm run lint`·`typecheck`·`build` PASS. `tests/test_llm_settings_browser.py`도 PASS(하위 탭 변경 영향).
- [ ] **Step 5: 커밋** — `feat: 설정 도구 탭과 설명·인자 팝업`

### Task 6: 문서 동기화와 전체 검증

**Files:**
- Modify: `docs/product-specs/agent-qa-spec.md`(설정 절), `docs/design-docs/agent-qa-design.md`(설정 화면 절에 도구 탭 한 줄과 링크), `docs/design-docs/agent-tools-settings-design.md`(`status: accepted`, `last_updated`), `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, 이 계획(`status: completed`)과 `docs/exec-plans/index.md`

- [ ] **Step 1: 문서 갱신** — 실제 코드 확인 → ARCHITECTURE → overview 순서(AGENTS.md).
- [ ] **Step 2: 전체 검증** — `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`, 브라우저 시험. 모두 PASS.
- [ ] **Step 3: `graphify update .`, `git diff`·시크릿 확인 후 커밋** — `docs: 에이전트 도구·스킬 설정 문서 동기화`
