---
type: Execution Plan
title: semantic_search 인자 정리
description: 다시 검색 턴 한도 제거, 인자 설명, 사람 조건 sender·recipient·to, 첨부 기본 끔과 조건 풀기 때 첨부 켜기, variants 제거
status: completed
last_updated: 2026-11-29
---

# semantic_search 인자 정리 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 메인 도구 `semantic_search`의 인자를 실제 쓰임에 맞게 정리한다. 다시 검색의 턴 한도를 없애고, 사람 조건을 `list_mails`와 같게 하며, 첨부 검색은 필요할 때만 켠다.

**Architecture:**
- 사람 조건은 QA 쪽에서 읽기 포트로 맞는 메일 번호 집합을 구한다(`list_mails`와 같은 SQL). 검색 서비스에는 일반적인 `mail_ids` 사전 필터로 넘긴다.
- 검색 기능 모듈(`features/search`)은 사람 규칙을 모른다.
- 다시 검색 방법 순서(검색어 재작성 → 조건 풀기 → OKF 탐색)와 호출당 방법마다 한 번 규칙은 그대로 둔다. 턴 한도만 지운다.

**Tech Stack:** Python 3.12, SQLite, LangGraph(바뀌지 않음).

**Spec:** [질문 탭 설계 — semantic_search 인자 정리](../design-docs/agent-qa-design.md#semantic_search-인자-정리-2026-11-29-사용자-결정), 규칙 1

## Global Constraints

- 모델에 보내는 설명 글은 설계 "모델에 보내는 설명"의 문구를 그대로 쓴다. `sender`·`recipient`·`to`는 `tools.py`의 `_QUERY`에 있는 같은 설명 객체를 재사용한다.
- 사람 값 해석은 `features/qa/domain/person_filter.parse_person`과 `app/qa_read.py`의 `_sender_clause`·`_received_clause`·`_recipient_clause`를 재사용한다. 새로 규칙을 만들지 않는다.
- 검색 탭의 `people` 필터, 질의 변환(`variants`를 만드는 검색 엔진 안쪽), 읽기·탐색 서브 에이전트 도구는 바꾸지 않는다.
- `find_attachment`는 바꾸지 않는다.
- `features/qa`는 `app`·다른 기능 모듈을 import하지 않는다(`uv run lint-imports`). `features/search`도 `features/qa`를 import하지 않는다.
- 자동 시험은 가짜 LLM·로컬만. 외부 API·`codex exec` 금지. `.env`·키 값을 읽거나 출력하지 않는다.
- 측정은 하지 않는다(사용자가 도구 수정 뒤 새 기준선을 잡는다).
- 문서·커밋 메시지·보고는 한국어. 코드 변경 뒤 `graphify update .`.

## Review Focus

1. `sender="me"`인데 내 주소를 모름 → 맞는 메일 0통 → 검색하지 않고 결과 없음으로 조건 풀기로 간다. 오류나 빈 결과로 끝나면 안 된다.
2. `sender="!me"`처럼 넓은 부정 조건에서도 사전 필터가 맞게 동작한다. 복원 메일 후보는 그 인용을 담은 실제 메일이 집합에 있으면 허용된다(기간 조건과 같은 `with_carrier_matches`).
3. 첨부 꺼짐(기본)에 다른 조건이 없어도 조건 풀기를 쓸 수 있고, 조건 풀기 뒤에는 `in_attachments=true`로 찾는다. 조건 기록(`conditions`)에도 그대로 남는다.
4. 옛 보고서 읽기: `research_over_two` 칸이 있는 보고서를 `qa track`·`--rejudge`가 그대로 읽는다. `--conditions-from`의 옛 조건(`variants`·`people`)은 버리고 버린 개수를 알린다.
5. 동시 실행(`parallel`)에서 임시 장부의 다시 검색 사용 횟수 합계가 맞다. 한도가 없어도 잠금으로 센다.

---

### Task 1: 다시 검색 턴 한도 없애기

**Files:**
- Modify: `src/mailmgr/features/qa/domain/limits.py`, `src/mailmgr/features/qa/domain/ledger.py`, `src/mailmgr/features/qa/semantic_search.py`, `src/mailmgr/features/qa/evaluation.py`, `src/mailmgr/app/cli.py`
- Test: `tests/features/qa/` 해당 시험(한도 2회에 기대던 시험은 새 규칙으로 고친다)

**Interfaces:**
- Produces: `next_strategy(tried, *, new_query=None, can_relax=False) -> Strategy | None`. `research_used` 인자를 없앤다. `can_relax`는 Task 3에서 첨부 꺼짐까지 포함한다. 이 Task에서는 지금의 `has_filters` 값을 넘긴다.
- `Ledger.use_research() -> None`: 사용 횟수만 1 올린다(잠금 유지, 자식 장부는 부모로 위임). `MAX_RESEARCH`는 지운다.

- [x] **Step 1: 실패하는 시험**
  - `test_research_not_limited_per_turn`: 한 턴에서 `semantic_search` 세 번이 각각 다시 검색을 쓴다. 세 번째도 `research_limit`으로 끝나지 않고, `ledger.research_used == 3` 이상이다.
  - `test_strategy_order_once_each`: `tried=[]`에서 새 검색어가 있으면 `rewrite`. `tried=["rewrite"]`에 `can_relax=True`면 `relax`. `tried=["rewrite","relax"]`면 `okf`. 셋 다 쓰면 `None`.
- [x] **Step 2: 실패 확인** — `uv run pytest tests/features/qa -k "research or strategy" -q`
- [x] **Step 3: 구현** — 위 시그니처. `direct` 모드의 `if tried or not ledger.use_research()`는 `if tried`로 바꾸고 사용 횟수를 센다. 평가의 `research_over_two` 계산·집계·CLI 출력("다시 검색 초과")을 지운다. 옛 보고서에 그 칸이 있어도 읽기(`qa track`·`--rejudge`·`--resume`)가 깨지지 않게 한다.
- [x] **Step 4: 통과 확인** — `uv run pytest -q`
- [x] **Step 5: 커밋** — `feat: 다시 검색의 턴 전체 횟수 한도 제거`

### Task 2: 검색 서비스의 `mail_ids` 사전 필터

**Files:**
- Modify: `src/mailmgr/features/search/service.py`, `src/mailmgr/features/search/query.py`(`_Request`), `src/mailmgr/features/search/domain/query.py`(필요하면)
- Test: `tests/features/search/` 해당 파일

**Interfaces:**
- Produces: 검색 서비스 `search(..., mail_ids: Collection[int] | None = None)`. `None`이면 지금과 같다. 집합이면 `_mail_eligibility`에 `m.id IN (SELECT value FROM json_each(?))`를 더하고 사전 필터를 켠다(`prefilter=True`). 복원 메일은 `with_carrier_matches`로 지금 기간 조건과 같게 처리한다.
- 검색 탭 API는 이 칸을 받지 않는다. 클라이언트 `filters`에 넣어도 무시한다.

- [x] **Step 1: 실패하는 시험**
  - `test_mail_ids_prefilter_limits_candidates`: 합성 메일 3통에 같은 낱말이 있고 `mail_ids={2}`이면 후보는 2번뿐이다.
  - `test_mail_ids_prefilter_allows_restored_by_carrier`: 복원 메일의 담은 메일이 집합에 있으면 복원 메일 후보가 남는다.
  - `test_search_api_ignores_mail_ids_filter`: 검색 API에 `filters.mail_ids`를 보내도 결과가 같다.
- [x] **Step 2~4**: 실패 확인 → 구현 → `uv run pytest -q`
- [x] **Step 5: 커밋** — `feat: 검색 서비스에 메일 번호 사전 필터`

### Task 3: `semantic_search` 인자와 설명

**Files:**
- Modify: `src/mailmgr/features/qa/tools.py`(스펙·실행), `src/mailmgr/features/qa/semantic_search.py`, `src/mailmgr/features/qa/ports.py`(`QaSearchPort.search`, `QaReadPort.mail_ids_matching`), `src/mailmgr/app/qa_search.py`, `src/mailmgr/app/qa_read.py`, 시험용 가짜 포트(`tests/features/qa/fakes.py` 등)
- Test: `tests/features/qa/test_tools*.py`, `tests/features/qa/test_semantic_search*.py`, `tests/test_qa_*.py` 해당 파일

**Interfaces:**
- 도구 스펙 `semantic_search`의 properties: `query`(필수), `period`(설계의 새 설명 + 형식 안내. 상대 기간 예시는 뺀다), `sender`·`recipient`·`to`(`_QUERY`의 객체 그대로), `in_attachments`(boolean, default false, 설계 설명). `variants`·`people`는 없다(`additionalProperties: false`라 보내면 인자 오류).
- `semantic_search(query, *, deps, ledger, budget, check_cancel, date_from=None, date_to=None, sender=None, recipient=None, to=None, in_attachments=False, evidence_mode="grader", history=False, explore_fallback=True) -> EvidenceResult`
- `QaReadPort.mail_ids_matching(query: MailQuery) -> frozenset[int]`: `list_mails`와 같은 WHERE(대상 메일·사람 조건)로 고른 메일 번호 전부. 쪽 나누기·한도 없음.
- `QaSearchPort.search(query, *, date_from=None, date_to=None, mail_ids: frozenset[int] | None = None, in_attachments=False, limit=8, evidence_chunks=1, ready_wait=15.0, check_cancel=None) -> SearchOutcome`
- 조건 풀기: `can_relax = bool(date_from or date_to or sender or recipient or to or not in_attachments)`. 풀면 기간·사람을 지우고 `in_attachments=True`. 조건 기록 `conditions`: `query, date_from, date_to, sender, recipient, to, in_attachments`(빈 값은 넣지 않아도 된다. 지금 기록 모양 규칙을 따른다).
- 사람 조건이 있고 `mail_ids_matching`이 빈 집합이면 검색 포트를 부르지 않고 후보 0으로 처리한다.

- [x] **Step 1: 실패하는 시험**
  - `test_semantic_search_spec_args`: 스펙 properties 키가 정확히 `{query, period, sender, recipient, to, in_attachments}`이고, `in_attachments.default is False`다. 도구·`query`·`period`·`in_attachments` 설명이 설계 문구를 포함한다.
  - `test_semantic_search_rejects_variants`: `variants`를 보내면 인자 오류다.
  - `test_sender_filter_uses_list_mails_rules`: 합성 메일(나→A, B→나, C→나 참조)에서 `sender="me"`·`recipient="me"`·`to="!me"`가 `list_mails`와 같은 메일 집합으로 검색을 거른다.
  - `test_me_unknown_relaxes`: 내 주소가 없고 `sender="me"`이면 검색 포트 호출 없이 조건 풀기로 다시 찾고, 두 번째 검색은 사람 조건 없이 `in_attachments=True`다.
  - `test_relax_turns_on_attachments_without_other_filters`: 조건 없이 첫 검색이 후보 0이면 조건 풀기로 `in_attachments=True` 재검색을 한다.
  - `direct` 모드도 같은 두 경우(빈 결과 → 조건 풀기 때 첨부 켬)를 확인한다.
- [x] **Step 2~4**: 실패 확인 → 구현 → `uv run pytest -q`
- [x] **Step 5: 커밋** — `feat: semantic_search 인자 정리(사람 조건 분리·첨부 기본 끔·variants 제거·설명)`

### Task 4: 근거 찾기 벤치마크와 기록 호환

**Files:**
- Modify: `src/mailmgr/features/qa/semantic_search_bench.py`, `src/mailmgr/app/cli.py`(안내 출력)
- Test: `tests/features/qa/test_semantic_search_bench*.py`

**Interfaces:**
- `load_conditions`는 옛 조건의 `variants`·`people`을 버리고, 버린 문항 수를 `ReplayedConditions`(또는 반환값)에 담는다. CLI가 "옛 조건 variants N건·people M건은 버렸습니다"를 한 줄 출력한다.
- 옛 조건에 `in_attachments`가 없으면 옛 기본값 `true`로 재현한다(그때 실제로 쓴 값). 새 기본 조건(`_conditions`)은 `false`다.

- [x] **Step 1: 실패하는 시험** — `test_load_conditions_drops_old_args`(옛 줄에 `variants`·`people` → 재현 조건에 없고 개수가 센다), `test_old_conditions_keep_attachments_true`.
- [x] **Step 2~4**: 실패 확인 → 구현 → `uv run pytest -q`
- [x] **Step 5: 커밋** — `feat: 근거 찾기 벤치마크의 옛 조건 호환`

### Task 5: 문서 동기화와 전체 검증

**Files:**
- Modify: `docs/design-docs/agent-qa-tools.md`(코드에서 도구 설명·글자 수 다시 뽑기, `list_unreplied` 줄 포함), `docs/ARCHITECTURE.md`, `overview/index.html`(`overview/OVERVIEW_GUIDE.md` 규칙), 이 계획 문서 체크와 `status: completed`, `docs/exec-plans/index.md` 줄

- [x] **Step 1**: 실제 코드 확인 → `ARCHITECTURE.md` → `overview/index.html` 순서로 동기화한다(다시 검색 한도, `semantic_search` 인자, 첨부 기본 끔).
- [x] **Step 2: 전체 검증** — `uv run pytest`, `uv run pytest -m "slow and not timing"`, `uv run pytest -m timing -n 0`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`, `cd web && npm run lint && npm run typecheck && npm run build`, `graphify update .`. 모두 종료 0.
- [x] **Step 3: 커밋** — `docs: semantic_search 인자 정리 구조 동기화`
