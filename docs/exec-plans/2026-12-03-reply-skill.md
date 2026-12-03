---
type: Execution Plan
title: / 스킬 명령·자동 완성과 회신 인터뷰 스킬 구현
description: 스킬 머리글 invocation·mode, / 명령 처리와 대화 단위 답장 모드, 질문 분류 continue, reply 스킬, 입력창 자동 완성·색칩·내장 명령, 문서 동기화
status: in-progress
---

# / 스킬 명령·자동 완성과 회신 인터뷰 스킬 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 질문 탭에서 켜진 스킬과 내장 명령을 `/`로 부르고(자동 완성·색칩), `/reply`로만 부르는 회신 인터뷰 스킬이 대화 단위 답장 모드에서 근거 검사 없이 인터뷰·작성 방안·초안·고치기를 이어 가게 한다.

**Architecture:** 서버는 질문 글 앞의 `/이름`을 순수 함수(`domain/commands.py`)로 읽어, 그래프의 준비 노드가 스킬 본문을 `read_skill` 결과와 같은 표지로 넣는다. `mode: interactive` 스킬이면 그 턴과, 질문 분류가 `mail`이 아닌 다음 턴들이 답장 모드이고, 모드의 제출은 기존 "근거 없는 답 받기" 경로로 받는다. 모드는 턴 `process.mode`에 남기고 러너가 마지막 완료 턴에서 읽어 넘긴다. 내장 명령과 자동 완성·색칩은 브라우저(`web/`)에서만 처리한다.

**Tech Stack:** Python 3.12, LangGraph, pytest(+Playwright 브라우저 시험 옵트인), React + TypeScript + Tailwind v4 + shadcn/ui.

**Spec:** [/ 스킬 명령과 회신 인터뷰 스킬 설계](../design-docs/reply-skill-design.md)

## Global Constraints

- 스킬 머리글: `invocation` 값은 `auto`(기본)·`user`, `mode` 값은 없음·`interactive`. `mode: interactive`는 `invocation: user`일 때만 허용, 아니면 그 스킬 파일을 건너뛴다(경고 한 줄).
- 내장 명령 이름(서버·화면 같은 목록): `new`, `clear`, `compact`, `context`, `model`, `rename`, `help`. 이 이름의 스킬 파일은 건너뛴다.
- 명령 모양: `^/([a-z][a-z0-9_]*)(?=\s|$)`. 모양이 아니면 보통 질문.
- `invocation: user` 스킬은 메인 스킬 목록 절·`read_skill`의 `name` 고를 값·도구 탭 글자 수 합계 계산에서 빠진다. `/` 명령이 아닌 질문의 메인 입력(시스템 추가분·도구 정의)과 분류기 입력이 바뀌기 전과 바이트 단위로 같아야 한다.
- 분류기의 모드 절 입력: 앞 턴 답의 앞부분 **1,000자**, 진행 중 작업 = 그 스킬의 description.
- 모드를 끝내는 분류 결과는 `mail`뿐. `continue`·`assistant`·`general`·실패·시간 초과는 잇는다.
- "앞 턴" = 이 대화에서 마지막으로 `status='done'`인 턴.
- 모르는·꺼진 스킬 명령 답 글: `사용할 수 없는 명령입니다: /이름` (모델 호출 없음).
- 이름 뒤 글이 비면 질문 글: `(대상을 지정하지 않음)`.
- `reply` 스킬 본문 2,800자 이하. 초안에 `[확인 필요]`를 쓰지 않는다.
- 화면 용어: 묶음 제목 "명령"·"스킬", 스킬 표시 "직접 호출"(`user`)·"자동"(`auto`), 빈 목록 "맞는 명령 없음", 바닥 줄 "↑↓ 고르기 · Enter/Tab 넣기 · Esc 닫기", `/rename` 인자 없을 때 "새 이름을 함께 적어 주세요".
- 자동 시험은 로컬·가짜 모델만. 외부 모델 호출은 Task 8에서 사용자 승인 뒤에만.

## Review Focus

- 답장 모드 중 사용자가 회신과 상관없는 메일 질문을 함: 분류 `mail`이면 그 턴은 근거를 요구하고 모드가 끝난다(→ Task 4 `test_mail_question_ends_mode`).
- 압축 뒤 이어 가는 답장 모드 턴: 스킬 본문이 다시 들어가 있다(→ Task 4 `test_reply_body_survives_compaction`).
- 한글 입력 중 `/` 목록에서 Enter: 조합 중 Enter는 무시되고, 조합이 끝난 Enter만 넣기(→ Task 6 `test_slash_menu_ignores_enter_while_composing`).
- 칩이 있는 상태로 보낸 뒤 새로 고침: 말풍선에 칩이 그대로, 저장 글은 `/reply …`(→ Task 6 `test_chip_survives_reload_in_bubble`).
- 실행 중 `/compact`·`/rename`: 고를 수 없고, 실행 중에도 `/new`·`/model`·`/help`는 동작(→ Task 7 `test_builtin_commands_while_running`).

---

### Task 1: 스킬 머리글 `invocation`·`mode`와 모델에 보이는 스킬 거르기

**Files:**
- Modify: `src/mailmgr/features/qa/skills.py`, `src/mailmgr/features/qa/tools.py` (`main_specs`, `Executor._read_skill` 주변), `src/mailmgr/features/qa/graph.py` (`main_addendum`), `src/mailmgr/features/qa/tool_catalog.py`
- Test: `tests/features/qa/test_skills.py`, `tests/features/qa/test_tool_settings.py`, `tests/features/qa/test_graph.py`

**Interfaces:**
- Produces: `Skill`에 `invocation: Literal["auto", "user"] = "auto"`, `mode: Literal["interactive"] | None = None` (둘 다 `compare=False` 아님, 기본값으로 기존 생성 호환)
- Produces: `BUILTIN_COMMANDS: frozenset[str]` (`skills.py`, Global Constraints의 7개)
- Produces: `model_skills(skills: Sequence[Skill]) -> tuple[Skill, ...]` — `invocation == "auto"`만
- Produces: 도구 탭 API 스킬 항목에 `"invocation"`, `"mode"` 키

- [x] **Step 1: 실패하는 시험**
  - `test_parse_invocation_and_mode`: 머리글에 `invocation: user`와 `mode: interactive` → `Skill.invocation == "user"`, `Skill.mode == "interactive"`. 칸이 없으면 `"auto"`, `None`.
  - `test_invalid_invocation_or_mode_skipped(tmp_path)` (parametrize): `invocation: always`, `mode: chat`, `mode: interactive` + `invocation: auto`, 이름 `compact`(내장 명령) → 설정 폴더의 그 스킬만 빠지고 `period_digest`는 남는다.
  - `test_user_skill_hidden_from_model`: `period_digest`(auto)와 `user` 스킬 하나를 가진 `Deps`로 `main_specs(...)`의 `read_skill` enum이 `["period_digest"]`, `main_addendum(...)`에 `user` 스킬 이름이 없다.
  - `test_main_input_unchanged_by_user_skill` (test_graph): `user` 스킬을 더하기 전과 뒤의 첫 `qa_main` 호출 메시지·도구 정의가 같다(가짜 모델이 받은 인자 비교).
  - `test_catalog_lists_invocation` (test_tool_settings): `GET /api/qa/tools`의 메인 스킬 항목에 `invocation`·`mode`가 있고, 켜진 도구 글자 수 합계가 `user` 스킬 유무와 상관없이 같다.
- [x] **Step 2:** `uv run pytest -m "slow or not slow" tests/features/qa/test_skills.py tests/features/qa/test_tool_settings.py tests/features/qa/test_graph.py` → 새 시험 실패 확인.
- [x] **Step 3:** 구현. `parse_skill`이 두 칸을 읽고 검사(틀리면 `ValueError`), 이름이 `BUILTIN_COMMANDS`면 `ValueError`. `main_addendum`의 `skill_catalog`, `main_specs`의 `read_skill` 조건·enum, `tool_catalog`의 `main_specs` 호출에는 `model_skills(...)`를 넘긴다. `reinject`와 `Deps.skills`는 모든 켜진 스킬 그대로(사용자 스킬 본문도 압축 뒤 되살아나야 한다).
- [x] **Step 4:** 위 명령으로 통과 확인, 전체 `uv run pytest`.
- [x] **Step 5:** 커밋 `feat: 스킬 머리글 invocation·mode와 사용자 호출 스킬 숨기기`.

### Task 2: `/이름` 명령 읽기와 스킬 본문 넣기

**Files:**
- Create: `src/mailmgr/features/qa/domain/commands.py`
- Modify: `src/mailmgr/features/qa/graph.py` (`run`, `build_graph`의 `prepare`), `src/mailmgr/features/qa/tools.py` (`Executor`에 읽은 스킬 표시)
- Test: `tests/features/qa/test_commands.py`, `tests/features/qa/test_graph.py`

**Interfaces:**
- Consumes: Task 1의 `Skill.invocation`·`mode`, `BUILTIN_COMMANDS`
- Produces: `@dataclass(frozen=True) class Command: name: str; rest: str` 와 `parse_command(question: str) -> Command | None` (`domain/commands.py`)
- Produces: `NO_TARGET = "(대상을 지정하지 않음)"`, `unknown_command_text(name: str) -> str` (`"사용할 수 없는 명령입니다: /" + name`)
- Produces: `Executor.mark_read_skill(name: str) -> None` (같은 턴의 `read_skill` 재호출이 "이미 읽은 스킬"을 받게)
- Produces: 실행 과정 `steps`의 `{"tool": "invoke_skill", "name": str, "status": "ok" | "unknown"}`

- [x] **Step 1: 실패하는 시험**
  - `test_parse_command` (parametrize): `"/reply 리플 검토"` → `Command("reply", "리플 검토")`, `"/reply"` → `Command("reply", "")`, `"/reply\n둘째 줄"` → rest `"둘째 줄"`, `"/2025 실적"`·`"/ 공백"`·`"/Reply"`·`"질문 /reply"` → `None`.
  - `test_invoked_skill_body_precedes_question` (test_graph): 켜진 `user` 스킬 `reply`로 `run("/reply 리플 검토", …)` → 첫 `qa_main` 메시지 중 `SKILL_BANNER`로 시작하고 본문을 담은 사람 메시지가 `새 질문: 리플 검토` 메시지 앞에 있고, 그 메시지 `response_metadata`에 `SKILL_KEY`가 있다. `steps`에 `invoke_skill`(`ok`).
  - `test_empty_rest_uses_no_target`: `run("/reply", …)` → `새 질문: (대상을 지정하지 않음)`.
  - `test_unknown_or_disabled_command_answers_without_model` (parametrize: 없는 이름, 꺼진 스킬, 내장 명령 `/new`): 가짜 모델 호출 0번, `answer.markdown == "사용할 수 없는 명령입니다: /이름"`, `outcome == "answered"`, `main_calls == 0`, `steps`에 `invoke_skill`(`unknown`).
  - `test_auto_skill_invocation_keeps_evidence_rules`: `/period_digest 이번 주` → 본문이 들어가고, 모델이 같은 턴에 `read_skill("period_digest")`를 부르면 "이미 읽은 스킬입니다"를 받고, 근거 번호 없는 제출은 지금처럼 되돌려진다.
- [x] **Step 2:** 시험 실패 확인.
- [x] **Step 3:** 구현. `run()`에서 `parse_command`로 읽고 이름이 `deps.skills`(켜진 스킬)에 없으면 그래프를 만들지 않고 `compose_unsourced(unknown_command_text(name))`로 `RunResult`를 돌려준다(장부는 이어받은 그대로). 있으면 `question`을 `rest or NO_TARGET`으로 바꿔 `build_graph`에 넘기고, `prepare`가 질문 메시지 앞에 `skill_result(skill, TOOL_RESULT_CHARS)` 사람 메시지를 `append(..., skill=(name, sha256))`로 넣는다(이어 묻기 문맥·`reinject`·`dialogue.skill_names`가 기존 경로로 따라온다). `auto` 스킬이면 `executor.mark_read_skill(name)`. `invalid_question` 검사는 바꾼 질문에 한다.
- [x] **Step 4:** 통과 확인, 전체 `uv run pytest`.
- [x] **Step 5:** 커밋 `feat: / 스킬 명령으로 스킬 본문 넣기`.

### Task 3: 질문 분류 `continue`와 모드 절

**Files:**
- Create: `src/mailmgr/prompts/qa_route.continue.md`
- Modify: `src/mailmgr/features/qa/domain/route.py`, `src/mailmgr/features/qa/route.py`
- Test: `tests/features/qa/test_route.py`

**Interfaces:**
- Produces: `CONTINUE = RouteKind("continue", unsourced_ok=True)`, `INTERACTIVE = RouteKind("interactive", unsourced_ok=True)` (domain/route.py, `KINDS`에는 넣지 않는다)
- Produces: `kind_of(value: object, *, allow_continue: bool = False) -> RouteKind`
- Produces: `@dataclass(frozen=True) class ActiveTask: description: str; previous_answer: str` (route.py)
- Produces: `classify(question, previous, *, llm, time_left, task: ActiveTask | None = None) -> Route`
- Produces: `PREVIOUS_ANSWER_CHARS = 1000`

- [x] **Step 1: 실패하는 시험**
  - `test_classify_without_task_input_unchanged`: `task=None`일 때 가짜 모델이 받은 메시지 목록이 지금과 같다(사람 메시지 하나, 같은 글).
  - `test_classify_with_task_adds_system_and_fields`: `task=ActiveTask("회신 인터뷰", "Q1 … " + "가"*2000)` → 메시지가 `[SystemMessage(qa_route.continue.md 본문), HumanMessage(...)]`, JSON에 `"active_task": "회신 인터뷰"`, `"previous_answer"` 길이 1,000.
  - `test_continue_only_with_task`: 모델 응답 `{"kind":"continue"}` → `task` 있으면 `CONTINUE`, 없으면 `MAIL`.
  - `test_failure_with_task_continues`: `task` 있을 때 실패·시간 초과·형식 오류 → `Route(CONTINUE, "failed", …)`. `task` 없으면 지금처럼 `MAIL`.
- [x] **Step 2:** 시험 실패 확인.
- [x] **Step 3:** 구현. `qa_route.continue.md` 내용(설계의 모드 절): 진행 중인 작업(`active_task`)과 앞 답(`previous_answer`)이 있다; 그 작업에 관한 답·확인·고치기 요청은 메일 내용을 가리키거나("3번은 김 책임이 말한 일정대로") 글 다듬기("더 공손하게")여도 `continue`; 작업과 상관없는 새 메일 질문만 `mail`; 출력 `{"kind":"continue"}` 형식. 기존 `qa_route.md`는 고치지 않는다.
- [x] **Step 4:** 통과 확인.
- [x] **Step 5:** 커밋 `feat: 질문 분류의 continue와 진행 중 작업 입력`.

### Task 4: 답장 모드 (들어가기·잇기·끝내기·받는 답·기록)

**Files:**
- Modify: `src/mailmgr/features/qa/graph.py` (`run`·`build_graph`의 `route_kind`·제출 처리·`finalize`·`process`), `src/mailmgr/features/qa/domain/answer.py` (`compose_unsourced`), `src/mailmgr/features/qa/store.py`, `src/mailmgr/features/qa/runner.py` (`_worker`·`_execute`)
- Test: `tests/features/qa/test_graph.py`, `tests/features/qa/test_store.py`, `tests/features/qa/test_runner.py`

**Interfaces:**
- Consumes: Task 2의 `parse_command`·`Command`, Task 3의 `ActiveTask`·`classify(task=…)`·`CONTINUE`·`INTERACTIVE`
- Produces: `run(..., mode_before: str | None = None, previous_answer: str = "")` — `mode_before`는 앞 턴 `process.mode`(스킬 이름)
- Produces: `process["mode"]: str` (모드인 턴만; 아니면 키 없음)
- Produces: `last_done_turn(conn, conversation_id: int, *, before_seq: int) -> dict[str, Any] | None` (store.py, `process`·`answer_md` 포함)
- Produces: `compose_unsourced(markdown, *, not_found=(), notices=(), strip_citations: bool = False) -> Answer` (`_MARKERS`로 근거 번호 표시 지움)

모드 판정(이 순서):
1. 이번 질문이 명령이고 그 스킬이 `mode: interactive` → 모드 = 스킬 이름, 분류 결과와 상관없이 `INTERACTIVE`로 받는다.
2. 이번 질문이 다른 명령 → 모드 없음(지금 규칙).
3. 명령이 아니고 `mode_before`가 켜진 `interactive` 스킬 이름 → `classify(..., task=ActiveTask(skill.description, previous_answer))`. 결과가 `mail`이면 모드 없음(그 턴은 지금 규칙), 아니면 모드 = `mode_before`, 받는 종류는 분류 결과(`continue`·`assistant`·`general`).
4. 그 밖 → 지금과 같다(`task=None`).

- [x] **Step 1: 실패하는 시험**
  - `test_interactive_command_accepts_unsourced_and_strips_numbers`: `/reply …` 턴에서 근거 번호 `[1]`이 섞인 제출(장부에 1번 있음)과 번호 없는 제출 모두 근거 확인 없이 받는다. 답 글에 `[1]`이 없고, `citations` 없음, `steps`에 `accept_unsourced`(`kind: "interactive"`), `process["mode"] == "reply"`, 근거 확인(`qa_verify`)·답 점검(`qa_coverage`) 호출 0번.
  - `test_mode_continues_on_continue_general_and_failure` (parametrize `continue`·`general`·`assistant`·실패): `mode_before="reply"`, 질문 `"1 네, 2 공식 보고체"` → 받고 `process["mode"] == "reply"`.
  - `test_mail_question_ends_mode`: `mode_before="reply"`, 분류 `mail` → 근거 번호 없는 제출이 지금처럼 되돌려지고 `"mode"` 키 없음.
  - `test_mode_accepts_on_finalize`: 모드 턴이 호출 상한에 닿은 마무리 호출의 근거 없는 제출도 받는다.
  - `test_mode_before_ignored_when_skill_disabled`: `reply`가 꺼져 있으면 `mode_before="reply"`여도 지금 규칙, 분류기 입력에 모드 절이 없다.
  - `test_other_command_ends_mode`: `mode_before="reply"`, `/period_digest 이번 주` → 모드 없음, 근거 규칙 그대로.
  - `test_reply_body_survives_compaction`: 모드 턴들 뒤 자동 압축이 일어난 다음 턴의 메인 메시지에 `reply` 본문이 다시 들어 있다(기존 `reinject` 시험 방식).
  - `test_last_done_turn_skips_failed_and_stopped` (test_store): 순서 done(mode reply) → failed → stopped인 대화에서 `last_done_turn(..., before_seq=4)`가 첫 턴을 돌려준다.
  - `test_runner_passes_mode_from_last_done_turn` (test_runner): 첫 턴 `process.mode="reply"`·`answer_md` 저장 뒤 실패 턴, 그다음 턴 실행 시 `run`이 `mode_before="reply"`, `previous_answer`=첫 턴 `answer_md`를 받는다(이어 쓰는 문맥이 있을 때와 옛 형식 둘 다).
- [x] **Step 2:** 시험 실패 확인.
- [x] **Step 3:** 구현. `route_kind()`의 자리에 모드 판정 결과를 쓰는 `accept_kind() -> RouteKind | None`(모드면 `INTERACTIVE`/분류 결과, 아니면 분류 결과)을 두고, 글로 낸 답(규칙 3 완화)과 `submit_answer` 처리에서 모드면 `draft.units` 유무·`final`과 상관없이 받는다. 모드인 턴의 조립은 `compose_unsourced(..., strip_citations=True)`, `notices` 없음. 러너는 대화 문맥이 있든 없든 `last_done_turn`으로 `mode_before`·`previous_answer`(`answer_md` 앞 1,000자)를 읽어 `run`에 넘긴다. 모드 판정의 스킬은 `deps.skills`(켜진 것)에서 찾는다.
- [x] **Step 4:** 통과 확인, 전체 `uv run pytest`, `uv run pytest -m "slow and not timing"`.
- [x] **Step 5:** 커밋 `feat: 대화 단위 답장 모드`.

### Task 5: `reply` 스킬 파일

**Files:**
- Create: `src/mailmgr/skills/reply/SKILL.md`
- Test: `tests/features/qa/test_skills.py`

**Interfaces:**
- Consumes: Task 1의 머리글 칸

- [x] **Step 1: 실패하는 시험** `test_package_reply_skill`: `load_skills()`에 `reply`가 있고 `invocation == "user"`, `mode == "interactive"`, 본문 2,800자 이하, 본문에 `thread_status`·`list_mails`·`➡️`·`이대로 쓸까요` 포함, `[확인 필요]`는 "쓰지 않는다"는 금지 문장 안에서만 나온다(그 밖에 없음).
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 설계 "스킬 파일 `reply`"의 여섯 단계(스레드 찾기 → 사실 모으기(묻지 않음) → 질문 묶음 → 작성 방안(사실 목록, 확인 전 쓰지 않음) → 초안(본문만) → 고치기)와 "답에 근거 번호·thread:·mail: 번호를 쓰지 않는다, 답은 submit_answer로"를 쓴다. 질문 묶음 형식은 `❓ **Q번호 – 제목**: 본문(선택지)` 다음 줄 `➡️ 추천`, "네"가 추천을 받아들이게. description은 설정 화면·자동 완성용 한 줄(예: "스레드를 읽고 받는 사람·어투·요점을 질문으로 확정한 뒤 회신 초안을 씁니다").
- [x] **Step 4:** 통과 확인.
- [x] **Step 5:** 커밋 `feat: 회신 인터뷰 스킬 reply`.

### Task 6: 입력창 자동 완성과 색칩 (스킬)

**Files:**
- Create: `web/src/slash-commands.ts`, `web/src/slash-menu.tsx`, `web/src/command-chip.tsx`
- Modify: `web/src/ask.tsx` (입력·보내기·말풍선), `web/src/components/prompt-kit/prompt-input.tsx` (입력창 앞 칩 자리와 키 처리 연결), `web/src/tool-settings.tsx` (스킬 줄 `/이름`·"직접 호출"/"자동")
- Test: `tests/features/qa/test_browser.py`, `tests/features/qa/test_tool_settings_browser.py`

**Interfaces:**
- Consumes: Task 1의 API 스킬 항목 `invocation`·`enabled`·`description`
- Produces (`slash-commands.ts`):
  - `type CommandItem = { name: string; kind: 'builtin' | 'skill'; description: string; invocation?: 'auto' | 'user'; takesArgument: boolean; disabled: boolean }`
  - `BUILTIN_COMMANDS: readonly CommandItem[]` (Global Constraints 7개, `compact`·`rename`만 `takesArgument`)
  - `filterCommands(query: string, items: CommandItem[]): { builtin: CommandItem[]; skill: CommandItem[] }` — 이름 앞부분 일치 먼저, 그다음 이름·설명 포함
  - `leadingCommand(text: string, items: CommandItem[]): { item: CommandItem; rest: string } | null` — 말풍선 칩용

- [x] **Step 1: 실패하는 브라우저 시험** (`MAILMGR_TEST_BROWSER=1`, 기존 `screen` 고정물, 스킬 목록은 가짜 API 응답 `reply`(user)·`period_digest`(auto)·꺼진 `off_one`)
  - `test_slash_menu_lists_enabled_skills_and_filters`: 입력에 `/` → `role=listbox`에 묶음 "명령"·"스킬", 스킬 묶음은 `/reply`(직접 호출)·`/period_digest`(자동)만, `off_one` 없음. `/re` → 스킬 줄은 `/reply`만. `/zz` → "맞는 명령 없음".
  - `test_slash_menu_keys_and_click`: ↓·Enter로 `/period_digest` 칩, Esc로 닫힘(글 `/` 남음), 마우스 클릭으로 `/reply` 칩. 목록이 떠 있을 때 Enter가 질문을 보내지 않는다(보낸 요청 0개).
  - `test_slash_menu_ignores_enter_while_composing`: `compositionstart` 중 Enter → 목록 그대로, 칩 없음. `compositionend` 뒤 Enter → 칩.
  - `test_chip_backspace_and_x`: 칩 뒤 글 맨 앞에서 Backspace 한 번 → 칩 사라지고 `/`·이름이 글로 돌아오지 않음. 칩의 ×도 같음. 이름 그대로 친 `/reply` + 공백도 칩이 된다.
  - `test_chip_survives_reload_in_bubble`: `/reply` 칩 + "리플 검토" 보냄 → 서버가 받은 질문 글 `"/reply 리플 검토"`, 말풍선에 칩(`/reply`)과 글, 새로 고침 뒤에도 같음.
  - `test_tool_tab_shows_slash_and_invocation` (test_tool_settings_browser): 스킬 줄에 `/reply`·"직접 호출", `/period_digest`·"자동".
- [x] **Step 2:** `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 uv run pytest -n 0 -m "slow or not slow" tests/features/qa/test_browser.py -k slash` → 실패 확인.
- [x] **Step 3:** 구현. 목록 자료는 질문 탭을 열 때 `GET /api/qa/tools`의 `qa_main` 스킬을 한 번 읽는다. 칩은 `textarea` 앞의 별도 요소(설계 "색칩"), 입력 상태는 `{ chip: CommandItem | null; text: string }`, 보낼 때 `chip ? '/' + chip.name + ' ' + text : text`. 목록은 `listbox`/`option`, 입력창에 `aria-activedescendant`, 칩 `aria-label="명령 /이름"`. 900px 미만에서도 입력창 위 같은 너비. 기존 한글 조합 중 Enter 무시 규칙을 목록 키 처리에도 쓴다.
- [x] **Step 4:** `npm run lint`, `npm run typecheck`, `npm run build`, 위 브라우저 시험 통과.
- [x] **Step 5:** 커밋 `feat: 질문 입력창 / 자동 완성과 색칩`.

### Task 7: 내장 명령

**Files:**
- Modify: `web/src/ask.tsx`, `web/src/qa-context.tsx` (`ContextBar`에 `open`/`onOpenChange` 제어 속성), `web/src/qa-model-picker.tsx` (`MainModelPicker`에 `open`/`onOpenChange`), `web/src/slash-menu.tsx` (`/help`의 거르지 않은 목록)
- Test: `tests/features/qa/test_browser.py`

**Interfaces:**
- Consumes: Task 6의 `CommandItem`·`BUILTIN_COMMANDS`·칩 상태
- Produces: `runBuiltin(name: string, argument: string): Promise<void>` (ask.tsx 안, 아래 표의 기존 함수 호출)

| 명령 | 호출하는 기존 동작 | 쓸 수 없는 때(흐림) |
|---|---|---|
| `/new`·`/clear` | 사이드바 새 대화와 같은 `navigate(null)` | — |
| `/compact [지시]` | `compact(instructions)` (500자까지) | 대화 없음, 실행 중 |
| `/context` | `ContextBar` 내역 열기 | 대화 없음 |
| `/model` | `MainModelPicker` 열기 | — |
| `/rename 새 이름` | 사이드바와 같은 이름 바꾸기 요청(100자까지) | 대화 없음, 실행 중 |
| `/help` | 거르지 않은 명령·스킬 목록 열기 | — |

- [x] **Step 1: 실패하는 브라우저 시험**
  - `test_builtin_commands_run_locally`: 대화가 있는 상태에서 `/new` 고르기 → 새 대화 화면(질문 요청 0개). `/clear`도 같음. `/compact` 칩 + "결정 사항 위주" 보내기 → 압축 요청 본문 `instructions == "결정 사항 위주"`, 질문 요청 0개. `/context` → 문맥 내역 열림. `/model` → 모델 고르기 열림. `/rename` 칩 + "리플 회신" → 이름 바꾸기 요청, 사이드바 제목 바뀜. `/help` → 모든 명령·스킬이 보이는 목록. 실행한 뒤 입력창 비어 있음.
  - `test_rename_without_argument_explains`: `/rename` 칩만 보내기 → "새 이름을 함께 적어 주세요", 요청 0개.
  - `test_empty_conversation_disables_compact`: 새 대화에서 `/` 목록의 `/compact`·`/context`·`/rename` 줄이 `aria-disabled="true"`이고 Enter로 고를 수 없다.
  - `test_builtin_commands_while_running`: 질문 실행 중 `/compact`·`/rename` 흐림, `/new`·`/model`·`/help`는 동작.
- [x] **Step 2:** 빌드 후 실패 확인.
- [x] **Step 3:** 구현. 인자 없는 명령은 목록에서 고르는 즉시 실행(칩 없음), `compact`·`rename`은 칩이 되고 보낼 때 실행. 칩 없이 글로 `/new`를 쳐서 보내도 같은 명령으로 실행한다(서버에 보내지 않는다). 실패하면 기존 동작이 보이는 오류 안내를 그대로 쓴다.
- [x] **Step 4:** lint·typecheck·build·브라우저 시험 통과.
- [x] **Step 5:** 커밋 `feat: 질문 탭 내장 / 명령`.

### Task 8: 문서 동기화와 실제 스레드 확인

**Files:**
- Modify: `docs/design-docs/agent-qa-design.md` (질문 분류 표에 `continue`·`interactive`, 근거 없는 답 받기에 답장 모드, 화면 입력창), `docs/design-docs/agent-tools-settings-design.md` (스킬 줄 표시·`invocation`), `docs/design-docs/reply-skill-design.md` (상태 구현, "발동 확인과 튜닝" 절), `docs/GLOSSARY.md` ("회신 인터뷰", "/ 명령"), `docs/product-specs/` (짧은 명세 `reply-interview-spec.md` + index), `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, `docs/exec-plans/index.md`(이 계획 상태)
- Test: 없음(검증 명령만)

- [x] **Step 1:** 실제 코드 확인 → 위 문서 → `overview/` 순서로 고친다(AGENTS.md 규칙). `docs/design-docs/agent-qa-tools.md`는 `read_skill` enum이 바뀌지 않으므로 그대로인지 확인만 한다(`uv run` 생성 스크립트가 있으면 다시 뽑아 차이 없음 확인).
- [x] **Step 2:** 전체 검증: `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`, `MAILMGR_TEST_BROWSER=1 uv run pytest -n 0 tests/features/qa/test_browser.py tests/features/qa/test_tool_settings_browser.py`, `graphify update .`.
- [x] **Step 3:** 커밋 `docs: / 명령·회신 인터뷰 문서 동기화`.
- [ ] **Step 4 (사용자 승인 뒤):** 사용자와 함께 평가 저장소 사본(`C:\Users\jinsu\mailmgr-eval\v1.2.0`)에서 서버를 띄워 실제 스레드 2~3개로 `/reply`를 돌린다. 확인: 스레드 찾기, 스레드에 있는 사실을 묻지 않음, 한 묶음의 질문이 서로 기대지 않음, 방안의 사실 목록과 초안 사실 일치, 초안 턴 답이 본문만. 문구를 고쳤으면 고친 이유와 바퀴별 결과를 설계 "발동 확인과 튜닝" 절에 남기고 커밋 `docs: reply 스킬 튜닝 기록`.
