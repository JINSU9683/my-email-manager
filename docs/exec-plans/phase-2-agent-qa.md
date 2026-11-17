---
type: Execution Plan
title: "P2 에이전트 질의응답 실행 계획"
description: 질문 탭(메인 ReAct 에이전트와 서브 에이전트, 이어 묻기, 출처 달린 답변, 답변 평가)과 사용자 프로필을 만드는 P2 단계의 작업별 체크리스트
status: in-progress
last_updated: 2026-11-14
---

# P2 에이전트 질의응답 실행 계획

> **실행 방식**: 작업마다 Orca codex 워커 한 명이 자기 worktree에서 구현한다(모델 `gpt-6.1-sol`, effort high). 조정자(Claude Code)는 문서·검토·검증 재실행·병합을 맡는다. 단계는 체크박스(`- [ ]`)로 진행을 표시한다.

**목표**: 질문 탭에서 메일 질문에 출처 달린 답변을 받고 이어 물을 수 있게 한다.

**구조**: LangGraph `StateGraph`로 만든 메인 ReAct 에이전트가 도구를 고르고, 원문을 읽는 일은 서브 에이전트(근거 찾기, 읽기·탐색, 근거 확인, 문의 판정)가 맡는다. 답변 규칙(출처, 다시 검색 횟수, 한도, 근거 확인)은 코드가 강제한다. 질문 대화는 qa 소유 표에 저장하고 실행은 서버의 백그라운드 스레드에서 돈다.

**기술**: Python 3.12, LangGraph 1.x, LangChain 채팅 모델(LLM 게이트웨이 경유), SQLite, FastAPI, React + TypeScript, react-markdown.

**명세와 설계**: 워커는 자기 작업을 시작하기 전에 아래 문서를 읽는다. 서명·이름·기본값은 설계 문서가 기준이다.

- [질문 탭 명세](../product-specs/agent-qa-spec.md), [사용자 프로필 명세](../product-specs/user-profile-spec.md)
- [질문 탭 설계](../design-docs/agent-qa-design.md), [ADR-0013](../design-docs/adr/0013-agent-structure.md)
- [모듈 구조](../design-docs/module-structure-design.md), [데이터 모델](../design-docs/data-model-design.md), [보안 정책](../SECURITY.md), [용어집](../GLOSSARY.md)

## 공통 제약

모든 작업에 적용된다.

- **브랜치**: 통합 브랜치는 `p2-agent-qa`다. 워커는 조정자가 만들어 준 worktree의 작업 브랜치(`p2/t{번호}-{이름}`)에만 커밋한다. push, `master`·통합 브랜치 변경, 다른 worktree 수정은 하지 않는다.
- **설치**: `uv sync`, `cd web && npm ci`. 전역 설치를 하지 않는다.
- **새 의존성**은 `langgraph>=1.2,<2`(T6), `react-markdown`·`remark-gfm`(T10)뿐이다. `uv.lock`·`package-lock.json`을 함께 커밋한다. 그 밖의 의존성이 필요하면 멈추고 조정자에게 묻는다.
- **시험은 로컬 모델만** 쓴다. 기본 시험은 가짜 모델(정해진 응답을 차례로 내는 가짜 `QaLlm`·가짜 채팅 모델)로 돌고, 실제 모델 시험은 `MAILMGR_TEST_LLM=1`일 때만 Ollama `gemma4:e4b`로 돈다. 외부 API와 `codex exec`를 호출하지 않고 `.env`를 읽지 않는다.
- **메일 데이터**: 시험은 합성 메일로 한다. 샘플(`pst_sample/2026-11-08_v1.0.0/`)은 git에 없으므로 필요한 작업의 worktree에 조정자가 복사한다. 샘플에서 나온 문항·메일 내용과 `tests/fixtures/search_eval/hard_v1.json`은 커밋하지 않는다.
- **로그**: 질문, 답변, 검색어, 도구 인자, 메일 원문, 예외 문구, API 키를 `server.log`·`ai_run`·저장하는 오류 값에 남기지 않는다.
- **모듈 경계**: `features/qa`는 다른 기능 모듈을 import하지 않는다. 연결은 `app/`에서 한다. `features/qa/domain`은 표준 라이브러리만 쓴다.
- **화면**: 문구는 한국어, 용어는 용어집을 따른다. 기존 화면의 컴포넌트·스타일 방식을 따른다.
- **문서**: 워커는 `docs/`를 고치지 않는다(T4의 설계 문서 "확정 배치" 절은 예외). 설계대로 구현할 수 없거나 설계가 틀렸다고 판단하면 멈추고 조정자에게 묻는다. 구현에 맞춰 요구사항을 낮추지 않는다.
- **순서**: 시험을 먼저 쓰고 실패를 확인한 뒤 구현한다. 커밋 메시지는 기존 형식(`feat:`·`fix:`·`test:` + 한국어 설명)을 따른다.
- **탐색**: 코드를 읽기 전에 `graphify query "<질문>"`을 먼저 쓴다. 코드를 고친 뒤 `graphify update .`을 돌린다.
- **완료 보고**: 바뀐 파일 목록, 아래 검증 명령의 출력 요약, 검증하지 못한 항목을 적는다.

전체 검증 명령(작업마다 관련 시험과 함께 돌린다. 화면을 고친 작업은 `web` 명령도 돌린다):

```
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run lint-imports
uv run mypy
cd web && npm run lint && npm run typecheck && npm run build
```

## 검토 초점

명세가 뜻하지만 빠뜨리기 쉬운 다섯 가지다. 줄마다 그 시험을 가진 작업을 적었다. 조정자는 병합 전에 이 시험이 있는지 확인한다.

1. **모델이 규칙을 어긴 응답**(도구 없이 글만, 깨진 JSON, 없는 도구 이름, 없는 근거 번호, 한 응답에 여러 도구): 교정·재시도를 거쳐 한도 안에서 끝나야 한다. → T1, T3, T7
2. **근거 문장이 원문과 조금 다름**: 공백·줄바꿈·말줄임 차이는 받아들이고, 글자를 바꾼 것은 거부해야 한다. → T3, T6
3. **실행 도중의 끊김**(새로 고침, 탭 이동, 서버 재시작, 중지 직후 늦게 온 결과, 실행 중 두 번째 질문·연속 클릭): 상태가 꼬이지 않고 화면이 이어 보여야 한다. → T7, T8, T10
4. **실행 중·실행 뒤에 메일이 바뀜**(제외로 바뀜, 완전 삭제, 복원된 메일이 실제 메일로 대체): 도구 결과·출처 카드·질문 대화가 그에 맞게 바뀌어야 한다. → T2, T3, T7, T8
5. **크기의 끝**(수만 자 메일·첨부, 100통 스레드, 수십 턴 대화, 메일 0통, 내 주소 없음): 문맥 초과 오류 없이 답하거나 이유를 알려야 한다. → T2, T6, T7, T10

## 진행 방식

- 동시에 도는 워커는 최대 3명이다. 조정자는 작업이 끝날 때마다 설계 일치 여부를 검토하고 검증 명령을 다시 돌린 뒤 `p2-agent-qa`에 병합한다. 문제가 있으면 같은 워커에 돌려보낸다.
- 다음 작업의 worktree는 선행 작업이 병합된 통합 브랜치에서 만든다.

| 물결 | 작업 | 선행 |
|---|---|---|
| 1 | T4(시안, 사용자 선택 대기), T1, T2 → 자리가 나면 T3, T5 | 없음 |
| 2 | T6 | T1, T2, T3 |
| 3 | T7 | T6 |
| 4 | T8, T9 | T7 |
| 5 | T10, T11 | T10은 T4·T5·T8, T11은 T8·T9 |
| 6 | T12 | T9 |
| 7 | T13 | 전부 |

물결 1에서 T2와 T3은 내용 없는 같은 파일(`features/qa/__init__.py`, `features/qa/domain/__init__.py`, `tests/features/qa/__init__.py`)을 각자 만든다. `tests/features/qa/conftest.py`는 T2만 만든다. 물결 4에서 T8과 T9는 `app/server.py`에 라우터 등록 한 줄씩을 더한다(병합 때 조정자가 합친다).

### 사용자 확인 지점

1. **문서 승인**(지금): 명세, 설계, ADR-0013, 이 계획. 승인 뒤에 문서를 커밋하고 워커를 시작한다.
2. **화면 시안 선택**(T4): 브라우저에서 시안을 보고 워커 채팅에 답한다.
3. **기준선과 합격선**(T12): 측정 숫자를 보고 답변 정확·출처 정확도·문항당 시간의 합격선을 정한다.
4. **최종 브라우저 확인**(T13): 확인 뒤에만 `master`에 병합하고 회사 전달 묶음을 만든다.

---

## T1. LLM 게이트웨이 도구 호출 경로와 에이전트 단계

선행: 없음. 설계: [LLM 단계와 게이트웨이 확장](../design-docs/agent-qa-design.md#llm-단계와-게이트웨이-확장).

**파일**

- 만듦: `src/mailmgr/core/llm/tools.py`, `src/mailmgr/prompts/qa_main.md`·`qa_evidence.md`·`qa_reader.md`·`qa_verify.md`·`qa_inquiry.md`·`qa_compact.md`, `tests/core/test_llm_tools.py`
- 고침: `src/mailmgr/core/llm/gateway.py`, `config.py`, `defaults.py`, `__init__.py`, `src/mailmgr/core/config/models.py`(`StageDocument.tool_mode`), `src/mailmgr/app/build/api.py`(`STAGE_LABELS`), `src/mailmgr/app/llm_api.py`(`group`·`tool_mode`), `web/src/llm-settings.tsx`(에이전트 묶음 숨김), `tests/core/prompt_hashes.json`, `tests/test_llm_settings.py`, `tests/test_llm_settings_browser.py`

**내놓는 것**: `ToolSpec`, `ToolCall`, `ToolsUnsupported`, `LlmResult.tool_calls`, `LlmGateway.prepare/invoke(..., tools=)`, `LlmGateway.input_chars(stage)`, `StageConfig.tool_mode`, 단계 `qa_main`·`qa_evidence`·`qa_reader`·`qa_verify`·`qa_inquiry`·`qa_compact`, `/api/llm/stages` 응답의 `group`·`tool_mode`.

**단계**

- [x] 시험 작성 후 실패 확인(`tests/core/test_llm_tools.py`)
- [x] `tools.py`: 자료형, JSON 방식의 지시문 만들기·메시지 변환·응답 해석
- [x] `gateway.py`: `tools` 인자, 표준 방식(`bind_tools`), 빈 글 규칙, `ToolsUnsupported` 변환, `input_chars`
- [x] `config.py`·`models.py`: `tool_mode` 저장·읽기·값 검사
- [x] `defaults.py`에 단계 6개, 프롬프트 6개 초판(설계 문서의 "프롬프트가 담아야 하는 것")
- [x] 단계 API에 `group`·`tool_mode`, "LLM 단계" 탭에서 에이전트 묶음 숨김
- [x] 검증 명령 통과 후 커밋

**시험**

```python
def test_native_tool_call_returns_tool_calls_and_allows_empty_text():
    # 가짜 채팅 모델이 AIMessage(content="", tool_calls=[{"name": "count_mails", "args": {"sender": "kim"}, "id": "c1"}])를 낸다
    result = gateway.invoke(conn, "qa_main", [HumanMessage("몇 통?")], DataClass.COMPANY_MAIL, tools=[COUNT])
    assert result.status == "done" and result.text == ""
    assert result.tool_calls == (ToolCall("c1", "count_mails", {"sender": "kim"}),)

def test_input_chars_uses_stage_settings_for_any_endpoint():
    assert gateway.input_chars("qa_main") == int((32768 - 2048 - 256) / 1.5)   # 로컬 Ollama도 같다
```

- `test_reply_without_text_and_tool_calls_is_invalid_and_retried`: 시도 횟수 = 재시도 + 1, 상태 `failed`
- `test_unknown_tool_name_is_invalid`: 두 방식 모두
- `test_json_mode_parses_single_tool_call`: 시스템 메시지에 도구 이름·인자 설명이 있고 `bind_tools`를 부르지 않는다
- `test_json_mode_invalid_reply_retries_then_fails`
- `test_json_mode_converts_tool_history`: 모델이 받은 메시지에 `ToolMessage`가 없고 도구 결과 글이 사용자 메시지에 있다
- `test_tools_unsupported_raises`: `bind_tools` 미구현과 서버의 도구 미지원 오류 둘 다
- `test_calls_without_tools_behave_as_before`: 빈 글은 여전히 `InvalidResponse`
- `test_stage_tool_mode_roundtrip_and_rejects_unknown_value`
- `test_default_agent_stages`: 6개 모두 `ollama`·`gemma4:e4b`·문맥 32768·`native`, 프롬프트가 읽힌다
- `test_stage_api_reports_group_and_llm_tab_hides_agent_stages`(브라우저)
- 옵트인: `test_local_model_native_tool_call`, `test_local_model_json_tool_call`

**수용 기준**: `tools` 없이 부르는 기존 단계 시험이 모두 그대로 통과한다. 표준·JSON 방식이 같은 호출 코드로 `tool_calls`를 돌려준다.

**검증**: `uv run pytest tests/core tests/test_llm_settings.py tests/test_llm_settings_browser.py tests/test_llm_rpm.py`와 전체 검증 명령.

## T2. 사용자 프로필, 내 주소, 읽기·검색 포트

선행: 없음. 설계: [포트](../design-docs/agent-qa-design.md#포트-featuresqaportspy), [사용자 프로필과 내 주소](../design-docs/agent-qa-design.md#사용자-프로필과-내-주소). 커밋을 A와 B로 나눈다.

**A. 프로필과 내 주소**

- 만듦: `src/mailmgr/core/config/profile.py`, `src/mailmgr/app/profile_api.py`, `tests/core/test_profile.py`, `tests/test_profile_api.py`
- 고침: `src/mailmgr/core/config/models.py`(`ProfileDocument`, `QaDocument`, `SettingsDocument`), `src/mailmgr/features/triage/service.py`(`owners`), `src/mailmgr/features/triage/mailbox.py`(`owner_filter`, 새 `owner_identity`), `src/mailmgr/app/server.py`(라우터), triage·메일함 기존 시험에 프로필 사례 추가

**B. 읽기·검색 포트**

- 만듦: `src/mailmgr/features/qa/__init__.py`, `features/qa/ports.py`(`QaLlm` 제외), `features/qa/domain/__init__.py`, `features/qa/domain/unreplied.py`, `src/mailmgr/app/qa_read.py`, `src/mailmgr/app/qa_search.py`, 기능별 읽기 함수(`features/ingestion/qa_read.py`, `features/interpretation/qa_read.py`, `features/attachments/qa_read.py`, `features/triage/qa_read.py` 중 필요한 것), `tests/features/qa/__init__.py`, `tests/features/qa/conftest.py`(합성 메일 저장소), `tests/features/qa/test_read_port.py`, `test_unreplied.py`, `test_search_port.py`
- 고침: `src/mailmgr/core/ports/search.py`, `src/mailmgr/features/search/query.py`, `src/mailmgr/core/embedding/readiness.py`와 그 준비 기한을 쓰는 곳(`ready_wait`)

**내놓는 것**: `Profile`·`load_profile`·`save_profile`, `owner_identity`, `GET/PUT /api/settings/profile`, `features/qa/ports.py`의 자료형과 `QaReadPort`·`QaSearchPort`, 구현 `app.qa_read.QaReader`·`app.qa_search.QaSearch`, `SearchPort.search(..., attachments=, ready_wait=)`.

**단계**

- [x] A 시험 작성·실패 확인 → 프로필 저장과 검사 → triage 주소 합치기와 자동 감지 이름 → API → 커밋
- [x] B 시험 작성·실패 확인 → `ports.py` → 구조화 조회(수 세기, 목록, 스레드) → 메일·파일·OKF 읽기 → 미회신 후보 → 검색 포트와 `ready_wait` → 커밋

**시험**

- `test_profile_roundtrip_and_validation`: 주소 소문자·중복 제거, 이름 11개·주소 형식 오류·길이 초과 거부
- `test_owners_union_profile_and_detected`: 감지 `a@x` + 프로필 `b@x` → 둘 다, 프로필이 비면 감지만
- `test_mailbox_to_me_chip_uses_profile_address`
- `test_profile_api_get_put`, `test_profile_put_rejects_bad_address_with_field`, `test_profile_saves_while_build_running`
- `test_count_and_list_agree_for_each_filter`: 기간·보낸 사람·참여자·폴더·첨부·등재 상태·`to_me` 각각에서 수와 목록 길이가 같다
- `test_list_order_and_limit_cap_50`
- `test_thread_of_orders_by_sent_time`
- `test_excluded_and_purged_mail_never_returned`: 수 세기·목록·스레드·`mail_text`·`file_text`·`rows`·검색 모두
- `test_mail_text_has_new_body_recipients_files`: 장식 이미지 없음, 이미지 설명 있음
- `test_file_text_requires_ownership`: 다른 메일의 파일 해시 → `None`
- `test_okf_read_rejects_escape`: `../mail.db`, 절대 경로, `files/x.png`, `.txt` → `None`
- `test_unreplied_candidates_conditions`: 통과 1통과, 조건을 하나씩 어긴 메일(내가 보냄, 기록 전용 자동 발송, To 4명에 이름 없음, 내가 답장함, 30일 밖, 복원된 메일)이 빠진다. To 4명이어도 이름이 본문에 있으면 통과한다
- `test_addressed_rule_pure`(`domain/unreplied.py`)
- `test_identity_empty_without_profile_and_sent_folder`
- `test_mailbox_filter_maps_query_to_mailbox_params`
- `test_search_port_returns_passages_and_passes_filters`: 검색 호출이 `rewrite=False`, `mode="hybrid"`
- `test_ready_wait_extends_semantic_wait`: 준비가 5초 걸리는 가짜 임베딩에서 기본값은 `keyword_only`, `ready_wait=15`는 아니다
- `test_search_tab_wait_unchanged`

**수용 기준**: 프로필이 비어 있을 때 triage·메일함 기존 시험이 그대로 통과한다. 메일함 성능 시험(`tests/perf/test_mailbox.py`)이 통과한다.

**검증**: `uv run pytest tests/core/test_profile.py tests/test_profile_api.py tests/features/qa tests/features/triage tests/features/viewer tests/features/search tests/perf/test_mailbox.py`와 전체 검증 명령.

## T3. qa 규칙과 저장

선행: 없음. 설계: [근거 장부](../design-docs/agent-qa-design.md#근거-장부), [답변 형식과 조립](../design-docs/agent-qa-design.md#답변-형식과-조립), [이어 묻기와 문맥 관리](../design-docs/agent-qa-design.md#이어-묻기와-문맥-관리), [저장](../design-docs/agent-qa-design.md#저장).

**파일**

- 만듦: `src/mailmgr/features/qa/domain/answer.py`, `excerpt.py`, `ledger.py`, `limits.py`, `context.py`, `src/mailmgr/features/qa/schema.py`, `store.py`, `tests/features/qa/test_answer.py`, `test_excerpt.py`, `test_ledger.py`, `test_limits.py`, `test_context.py`, `test_store.py`, `test_purge.py`(빈 `__init__.py` 세 개는 T2와 같게)
- 고침: `src/mailmgr/app/assembly.py`(`MIGRATIONS`), `pyproject.toml`(import-linter 기능 독립·도메인 순수성 계약에 `mailmgr.features.qa`, `mailmgr.features.qa.domain`)

**내놓는 것**(매개변수는 구현하며 정하고 문서 문자열에 적는다. T6·T7이 병합된 코드를 읽고 쓴다)

- `answer.parse_draft`(Markdown → 출처 있는 단위와 출처 없는 단위), `answer.compose`(남길 단위와 장부 → 최종 Markdown, 출처, 메일 번호들)
- `excerpt.find_excerpt(source, excerpt) -> bool`
- `ledger.Ledger`: 근거(`passage`·`meta`·`query`)와 이미지 등록·조회, 다시 검색 횟수, 찾아본 조건
- `limits.Budget`(호출·시간 한도, 가짜 시계 주입), `limits.next_strategy`(다시 검색 방법 고르기), `MAX_RESEARCH = 2`
- `context.history_text`, `context.plan_compaction`
- `store`: 턴 만들기·끝내기(`running`일 때만)·실패·중지·되돌리기, 재시작 때 실패 처리, 질문 대화 목록·조회·삭제, 이전 턴 읽기, 요약 저장, 평가 결과 저장·조회

**단계**

- [x] 도메인 시험 작성·실패 확인 → `excerpt` → `ledger` → `answer` → `limits` → `context` → 커밋
- [x] 저장 시험 작성·실패 확인 → `schema.py`(표와 완전 삭제 트리거) → `store.py` → 조립·import 계약 → 커밋

**시험**

```python
def test_paragraph_units_split_at_markers():
    draft = parse_draft("A다. B다. [1] C다. [2][3] D다.", known={1, 2, 3})
    assert [(u.text, u.evidence) for u in draft.units] == [("A다. B다.", (1,)), ("C다.", (2, 3))]
    assert draft.unsourced == ("D다.",)

def test_ellipsis_pieces_in_order():
    source = "납품은 11월 20일로 확정되었습니다.\n검수는 그 다음 주에 진행합니다."
    assert find_excerpt(source, "납품은 11월 20일로 … 다음 주에 진행합니다.")
    assert not find_excerpt(source, "다음 주에 진행합니다. … 납품은 11월 20일로")
    assert not find_excerpt(source, "납품은 11월 21일로 확정되었습니다.")
```

- 답변: `test_list_and_nested_items`, `test_table_rows_are_units_header_is_not`, `test_lead_in_line_kept_only_with_following_units`, `test_code_block_follows_previous_unit`, `test_marker_forms`(`[3]`, `[3][5]`, `[3, 5]`), `test_unknown_evidence_number_is_ignored`, `test_heading_is_not_a_unit`
- 조립: `test_compose_renumbers_by_mail_and_links`(같은 메일의 근거 둘 → 번호 하나, `[1](#cite-1-0)` 꼴), `test_compose_query_citation_has_own_number`, `test_compose_drops_removed_units_and_orphan_lead_in`, `test_compose_images_only_from_cited_mails`, `test_compose_same_mail_twice_in_unit_single_marker`, `test_outcome_answered_partial_unknown`
- 근거 문장: `test_whitespace_and_newlines_ignored`, `test_length_bounds`(공백 뺀 7자·301자 거부), `test_nfc_normalization`
- 장부: `test_numbers_start_at_one_across_kinds`, `test_add_passage_rejects_text_not_in_source`
- 한도: `test_budget_calls_and_time`(가짜 시계), `test_next_strategy_order`(재작성 → 완화 → OKF, 필터 없으면 완화 건너뜀, 새 검색어 없으면 재작성 건너뜀, 2회 뒤 `None`)
- 문맥: `test_compaction_starts_over_70_percent_and_stops_under_50`, `test_latest_turn_never_summarized`, `test_history_strips_cite_links_and_skips_failed_turns`
- 저장: `test_create_finish_roundtrip`, `test_finish_only_when_running`, `test_delete_conversation_cascades`, `test_fail_interrupted_marks_running_turns`, `test_title_is_first_question_prefix`, `test_turn_mail_includes_removed_unit_mails`, `test_error_stores_code_only`
- 완전 삭제: `test_restored_replaced_repoints_citations_and_keeps_conversation`, `test_other_reason_deletes_whole_conversation`, `test_purge_of_uncited_mail_changes_nothing`, `test_deleting_cited_restored_mail_row_does_not_fail`, `test_no_foreign_key_to_mail`

**수용 기준**: `uv run lint-imports`가 qa를 포함한 계약으로 통과한다. 정규화의 복원 메일 정리 시험(`tests/features/ingestion`)이 그대로 통과한다.

**검증**: `uv run pytest tests/features/qa tests/features/ingestion tests/core/test_store.py tests/core/test_events.py`와 전체 검증 명령.

## T4. 화면 시안과 선택

선행: 없음. 사용자 확인 지점 2. 설계: [화면](../design-docs/agent-qa-design.md#화면).

- [x] 워커가 Visual Companion(superpowers brainstorming 스킬의 `visual-companion.md`)으로 시안 서버를 띄운다. 시안 파일은 worktree의 `.superpowers/brainstorm/`에 둔다(커밋하지 않음).
- [x] 주제 넷마다 2~3안을 만든다: ① 전체 배치와 비율(사이드바·대화·출처), ② 출처 영역의 목록·뷰어 배치(위아래로 나눔 / 목록에서 뷰어로 전환), ③ 답변 안 출처 번호와 "과정 보기"의 모양, ④ 좁은 화면(900px 미만). 색·글꼴·카드 모양은 지금 앱(`web/src`)과 맞춘다.
- [x] 사용자가 브라우저에서 보고 워커 채팅에 답한다. 고친 안이 필요하면 되풀이한다.
- [x] 고른 안을 설계 문서의 "확정 배치" 절에 적는다: 영역별 너비·비율, 사이드바 접기, 출처 영역 동작, 출처 번호·진행 단계·과정 보기 모양, 좁은 화면 동작. 문서만 커밋한다.

**수용 기준**: 네 주제 모두 사용자가 고른 안이 문서에 있고, T10 워커가 그 절만 읽고 배치를 구현할 수 있다.

## T5. 뷰어의 근거 문장 강조

선행: 없음. 설계: [메일 뷰어의 근거 위치 강조](../design-docs/mail-viewer-design.md#근거-위치-강조).

**파일**: 고침 `web/src/viewer.tsx`(필요하면 강조 함수를 `web/src/highlight.ts`로 분리), `tests/features/viewer/test_browser.py`.

**내놓는 것**: `ViewerContent` 속성 `highlight?: { text: string; fallback?: string; attachmentId?: number | null; blobHash?: string | null }`. 따로 연 뷰어의 주소 조각 `/mail/{번호}#find=<글>&fallback=<글>&file=<해시>`(값은 URL 인코딩).

**단계**

- [x] 브라우저 시험 작성·실패 확인
- [x] 글자로 찾는 강조(공백·줄바꿈 무시, 표 칸에 걸친 글), `fallback`, 첨부·이미지 근거일 때 파일 칩 강조와 추출 텍스트 열기
- [x] 주소 조각 읽기, 기존 `?chunk=` 유지
- [x] 검증 명령 통과 후 커밋

**시험**: `test_find_fragment_highlights_and_scrolls`, `test_find_ignores_whitespace_and_spans_table_cells`, `test_find_uses_fallback_when_sentence_missing`, `test_find_file_evidence_highlights_chip_and_opens_text`, `test_no_highlight_when_nothing_matches`, `test_chunk_query_still_works`, `test_fragment_text_not_in_server_requests`.

**수용 기준**: 기존 뷰어·메일함 브라우저 시험이 그대로 통과한다. 본문 iframe의 격리 설정(sandbox, CSP)을 바꾸지 않는다.

**검증**: `uv run pytest tests/features/viewer`와 `web` 검증 명령.

## T6. 서브 에이전트 넷

선행: T1, T2, T3. 설계: [서브 에이전트](../design-docs/agent-qa-design.md#서브-에이전트), [코드가 강제하는 규칙](../design-docs/agent-qa-design.md#코드가-강제하는-규칙).

**파일**

- 만듦: `src/mailmgr/features/qa/evidence.py`, `reader.py`, `verify.py`, `inquiry.py`, `tests/features/qa/fakes.py`(가짜 `QaLlm`·읽기 포트·검색 포트), `tests/features/qa/test_evidence.py`, `test_reader.py`, `test_verify.py`, `test_inquiry.py`
- 고침: `src/mailmgr/features/qa/ports.py`(`QaLlm`, 포트 묶음 `Deps`), `src/mailmgr/prompts/qa_evidence.md`·`qa_reader.md`·`qa_verify.md`·`qa_inquiry.md`, `pyproject.toml`·`uv.lock`(`langgraph`)

**받는 것**: T1의 `ToolSpec`·`ToolCall`·`LlmResult`, T2의 포트와 자료형, T3의 `Ledger`·`Budget`·`next_strategy`·`find_excerpt`·`parse_draft`.

**내놓는 것**: `evidence.find_evidence`, `reader.explore`, `verify.verify`(실패 시 `VerifyFailed`), `inquiry.unreplied`, `ports.QaLlm`, `ports.Deps(read, search, llm)`. 네 함수 모두 장부·한도·중지 확인 함수를 받는다.

**단계**

- [x] `fakes.py`와 시험 작성·실패 확인
- [x] 근거 찾기(검색 → 채점 → 글자 비교 → 다시 검색 순서 → 이미지)
- [x] 읽기·탐색(`StateGraph`, 도구 다섯, 원천 번호, 호출 상한, 문맥 줄이기)
- [x] 근거 확인(묶음 12, 개수 숫자 검사, 실패 처리)
- [x] 문의 판정(묶음 10, 시간 한도, 내 주소 없음)
- [x] 프롬프트 다듬기, 검증 명령 통과 후 커밋

**시험**

- 근거 찾기: `test_relevant_candidates_become_evidence`, `test_quote_not_in_passage_dropped_and_candidate_irrelevant`, `test_no_relevant_rewrites_then_relaxes_filters`(검색 3회, `research_used == 2`), `test_without_filters_rewrites_then_explores_okf`, `test_research_budget_shared_across_calls`, `test_keyword_only_flag_propagates`, `test_images_of_relevant_mails_max_three`, `test_grader_invalid_reply_means_no_evidence_without_research`, `test_llm_unavailable_propagates`, `test_cancel_between_steps`, `test_search_never_calls_query_rewrite_stage`
- 읽기·탐색: `test_reads_then_reports_verified_quotes`, `test_step_cap_forces_report_only_call`, `test_paging_and_trim_keep_sources_for_comparison`, `test_cannot_read_excluded_mail_or_foreign_file`, `test_okf_escape_returns_error_text`, `test_tool_results_start_with_data_banner`
- 근거 확인: `test_supported_kept_unsupported_removed`, `test_unit_missing_in_reply_is_unsupported`, `test_count_claim_must_contain_result_number`, `test_batches_of_twelve`, `test_call_failure_raises_verify_failed`, `test_meta_evidence_text_excludes_summary`
- 문의 판정: `test_only_inquiries_latest_first_with_limit`, `test_batches_of_ten_and_missing_is_not_inquiry`, `test_time_budget_returns_partial_notice`, `test_no_identity_returns_notice_without_llm_call`
- 옵트인: `test_local_grader_marks_obvious_passage`, `test_local_verify_rejects_contradiction`, `test_local_inquiry_separates_question_from_notice`

**수용 기준**: 서브 에이전트의 어떤 경로도 쓰기 연결·네트워크·파일 쓰기를 쓰지 않는다(인자로 받지 않는다).

**검증**: `uv run pytest tests/features/qa`와 전체 검증 명령.

## T7. 메인 에이전트와 실행 관리

선행: T6. 설계: [메인 에이전트](../design-docs/agent-qa-design.md#메인-에이전트), [실행 관리](../design-docs/agent-qa-design.md#실행-관리-runnerpy), [실행 과정과 상세 기록](../design-docs/agent-qa-design.md#실행-과정과-상세-기록).

**파일**

- 만듦: `src/mailmgr/features/qa/tools.py`, `graph.py`, `compact.py`, `runner.py`, `trace.py`, `settings.py`, `src/mailmgr/app/qa_llm.py`, `src/mailmgr/app/qa.py`(러너 조립), `tests/features/qa/test_tools.py`, `test_graph.py`, `test_compact.py`, `test_runner.py`, `test_trace.py`, `tests/test_qa_llm.py`, `tests/features/qa/test_local_e2e.py`(옵트인)
- 고침: `src/mailmgr/prompts/qa_main.md`, `qa_compact.md`

**내놓는 것**

- `runner.QaRunner`: `start(conversation_id, question) -> (conversation_id, turn_id)`(실행 중이면 `Busy`), `status(turn_id)`(진행 단계와 지난 시간), `stop(turn_id)`, `retry(turn_id)`, `run_once(question, history)`(저장 없이 결과만, 평가용), `busy()`, `close()`
- `app.qa.build_runner(...)`: 포트 구현(T2의 `QaReader`·`QaSearch`, 이 작업의 `QaLlm` 구현)과 적재 작업자의 활동 알림을 연결
- `settings.Limits`·`load_limits`·`save_limits`, `trace.enabled()`·`trace.directory(data_dir)`·`trace.read(data_dir, turn_id)`·`trace.remove(data_dir, turn_ids)`

**단계**

- [x] 시험 작성·실패 확인
- [x] 도구 정의와 실행기(결과 글 형식, 표지, 3,000자 상한)
- [x] 그래프(`prepare`·`agent`·`tools`·`finalize`·`verify`·`compose`), 교정 메시지, 한도와 마무리
- [x] 대화 요약과 실행 중 문맥 줄이기
- [x] 러너(스레드, 진행 단계, 중지, 다시 시도, 재시작 처리, 오류 코드, 활동 알림), 상세 기록
- [x] `app/qa_llm.py`(분리 호출·실행 기록 저장·GPU 임대), `app/qa.py`
- [x] 프롬프트 다듬기, 검증 명령 통과 후 커밋

**시험**

- 그래프: `test_search_question_end_to_end`, `test_text_only_reply_gets_correction_and_counts`, `test_multiple_tool_calls_run_first_three_and_submit_must_be_alone`, `test_unsourced_units_rejected_once_then_dropped`, `test_call_limit_forces_finalize_with_submit_only`, `test_time_limit_forces_finalize`, `test_finalize_without_valid_submit_is_unknown`, `test_verify_failure_fails_turn_without_answer`, `test_unknown_outcome_lists_searched_conditions`, `test_keyword_only_notice`, `test_count_question_cites_query_with_mailbox_filter`, `test_followup_reads_previous_source_mail`, `test_tool_results_have_banner_and_cap`, `test_hundred_mail_thread_result_is_capped_with_remainder_count`, `test_system_message_never_contains_mail_text`, `test_in_run_trimming_keeps_evidence_citable`, `test_main_calls_never_exceed_max_calls`
- 요약: `test_compaction_over_threshold_saves_and_reuses_summary`
- 러너: `test_start_running_then_done`, `test_second_start_raises_busy`, `test_stop_marks_stopped_and_discards_late_result`, `test_retry_reruns_same_turn`, `test_interrupted_turns_failed_on_startup`, `test_llm_unavailable_maps_to_code_without_message`, `test_tools_unsupported_maps_to_code`, `test_source_gone_fails_turn`, `test_grace_timeout_fails_turn`, `test_progress_visible_while_running`, `test_activity_notified_each_step`, `test_no_question_or_answer_text_in_log_and_ai_run`
- 상세 기록: `test_trace_off_writes_nothing`, `test_trace_on_writes_jsonl_per_turn`, `test_trace_read_returns_lines_of_turn`, `test_trace_prunes_files_older_than_seven_days`, `test_trace_prunes_files_of_deleted_turns`
- LLM 연결: `test_runs_saved_in_short_transactions`, `test_local_ollama_uses_gpu_lease`, `test_time_left_becomes_wait_limit`
- 옵트인: `test_local_model_answers_synthetic_question_with_correct_citation`(표준·JSON 방식 각각)

**수용 기준**: 명세의 수용 기준 가운데 화면이 필요 없는 항목(출처, 모름, 다시 검색 횟수, 한도, 근거 확인, 이어 묻기, 긴 대화, 중지, 재시작, 로그)이 가짜 모델 시험으로 확인된다.

**검증**: `uv run pytest tests/features/qa tests/test_qa_llm.py`와 전체 검증 명령.

## T8. API

선행: T7. 설계: [API](../design-docs/agent-qa-design.md#api-appqa_apipy-appprofile_apipy).

**파일**: 만듦 `src/mailmgr/app/qa_api.py`, `tests/test_qa_api.py`. 고침 `src/mailmgr/app/server.py`(라우터, 러너 수명, 시작 때 실패 처리), `src/mailmgr/app/observability.py`(질문 실행·상태 조회를 사용자 활동으로).

**내놓는 것**: `/api/qa/conversations`, `/api/qa/conversations/{id}`, `/api/qa/ask`, `/api/qa/turns/{id}`, `/api/qa/turns/{id}/stop`·`/retry`·`/trace`, `/api/qa/settings`, `/api/qa/settings/limits`, `/api/qa/settings/stages`. 응답 모양은 설계 문서대로다.

**단계**

- [x] 시험 작성·실패 확인 → 질문 대화·턴 API → 설정 API → 서버 연결과 활동 → 검증 명령 통과 후 커밋

**시험**: `test_ask_creates_conversation_and_turn`, `test_ask_while_running_409_with_reason`, `test_question_length_422_with_field`, `test_turn_running_then_done_payload`(출처·근거 문장·조회 조건 모양), `test_stop_within_one_second_and_no_answer_saved`, `test_retry_failed_turn`, `test_delete_conversation`, `test_delete_running_conversation_stops_first`, `test_conversation_list_order_and_running_flag`, `test_gone_mail_marked_in_citation`, `test_limits_roundtrip_and_bounds`, `test_bulk_stage_change_touches_only_six_agent_stages`, `test_trace_status_reflects_env`, `test_turn_trace_404_without_file_and_lines_with_file`, `test_delete_conversation_removes_trace_files`, `test_ask_and_poll_count_as_activity`, `test_host_origin_checks_apply`, `test_startup_marks_interrupted_turns_failed`.

**검증**: `uv run pytest tests/test_qa_api.py tests/features/qa tests/test_stability.py`와 전체 검증 명령.

## T9. 답변 평가

선행: T7. 설계: [답변 평가](../design-docs/agent-qa-design.md#답변-평가-evaluationpy).

**파일**: 만듦 `src/mailmgr/features/qa/evaluation.py`, `src/mailmgr/app/qa_eval_api.py`, `tests/features/qa/test_evaluation.py`, `tests/test_qa_eval_cli.py`. 고침 `src/mailmgr/app/cli.py`(`qa eval`), `src/mailmgr/app/server.py`(라우터). 커밋하지 않는 파일: `pst_sample/2026-11-08_v1.0.0/qa_followups_v1.json`.

**내놓는 것**: `evaluation.evaluate`(문항, 실행 함수, 진행 알림, 중지 확인 → 요약), `evaluation.load_qa_file`, CLI `mailmgr qa eval`, `/api/qa/eval`(시작·조회·중지).

**단계**

- [x] 시험 작성·실패 확인 → 지표 계산 → 문항 읽기(QA 파일, 검색 평가 세트, 이어 묻기) → CLI(`--sample`, `--report`, `--resume`) → API → 커밋
- [x] 이어 묻기 2턴 대화 10개를 샘플 메일로 쓴다. 형식은 `[{"id", "type": "followup", "turns": [{"question", "must_contain", "evidence": [{"message_id"}]}, …]}]`이고, 둘째 질문은 첫 턴을 가리켜야 답할 수 있어야 한다. 조정자가 검수한다.

**시험**: `test_citation_accuracy_counts_any_answer_mail`, `test_unknown_rate_and_unresolved_accuracy`, `test_answer_accuracy_ignores_case_and_spaces`, `test_mandatory_checks_count_unsourced_units_and_research_over_two`, `test_followup_scores_second_turn_with_first_turn_history`, `test_sample_is_stratified_and_seeded`, `test_resume_skips_reported_questions`, `test_without_qa_file_uses_search_eval_questions`, `test_eval_run_stores_numbers_only`, `test_cli_writes_report_and_prints_summary`, `test_eval_api_start_progress_stop`, `test_eval_and_turn_are_mutually_exclusive`. 샘플이 있을 때만: `test_followups_file_well_formed`(10개, 각 2턴, 메시지 ID가 샘플에 있음).

**검증**: `uv run pytest tests/features/qa/test_evaluation.py tests/test_qa_eval_cli.py`와 전체 검증 명령.

## T10. 질문 탭 화면

선행: T4, T5, T8. 설계: [화면](../design-docs/agent-qa-design.md#화면)과 "확정 배치".

**파일**: 만듦 `web/src/ask.tsx`, `web/src/markdown.tsx`, 스타일 파일(기존 방식), `tests/features/qa/test_browser.py`. 고침 `web/src/App.tsx`(탭·해시), `web/src/search.tsx`(결과 카드 내보내기), `web/package.json`·`package-lock.json`.

**단계**

- [x] 브라우저 시험 작성·실패 확인(합성 서버와 가짜 모델 대본)
- [x] Markdown 렌더러(허용 요소, 출처 번호 버튼, 앱 이미지 주소만)
- [x] 이전 대화 목록(슬라이드 창)·대화 영역·출처 영역(확정 배치), 폴링과 이어 보기, 중지·다시 시도, 안내 문구, 과정 보기, 상세 기록 표시
- [x] 출처 번호 → 뷰어 강조(T5), 조회 조건 출처 → 메일함 필터, 좁은 화면
- [x] 검증 명령 통과 후 커밋

**시험**: `test_ask_shows_progress_then_answer_with_citations`, `test_citation_click_opens_viewer_and_highlights_sentence`, `test_query_citation_lists_mails_and_opens_mailbox_filter`, `test_reload_while_running_resumes`, `test_stop_then_retry`, `test_second_question_blocked_while_running`, `test_double_submit_sends_one_question`, `test_followup_and_sidebar_list_delete`, `test_notices_removed_count_not_found_keyword_only_no_identity`, `test_unknown_answer_shows_searched_conditions`, `test_markdown_table_list_bold_and_zero_external_requests`(답변에 외부 이미지·외부 링크·HTML·스크립트를 넣은 대본), `test_answer_image_enlarges_and_opens_mail`, `test_gone_source_card`, `test_trace_badge_when_enabled`, `test_process_view_shows_steps_and_removed_units`, `test_process_view_expands_trace_as_plain_text`, `test_narrow_layout`, `test_tab_hidden_before_first_wave`, `test_hash_routes`, `test_empty_state_without_conversations`.

**수용 기준**: 확정 배치의 치수·동작과 같다. 기존 검색·메일함·뷰어 브라우저 시험이 통과한다.

**검증**: `uv run pytest tests/features/qa/test_browser.py tests/features/search/test_browser.py tests/features/viewer`와 `web` 검증 명령.

## T11. 설정: 에이전트 탭, 답변 평가, 사용자 프로필 카드

선행: T8, T9. 설계: [설정 화면](../design-docs/agent-qa-design.md#설정-화면).

**파일**: 만듦 `web/src/agent-settings.tsx`, `web/src/profile.tsx`, `tests/test_agent_settings_browser.py`. 고침 `web/src/build.tsx`(하위 탭 "에이전트", 일반 탭 맨 위 카드), `web/src/llm-settings.tsx`(단계 편집 컴포넌트 내보내기, 도구 호출 방식 선택), `web/src/http.ts`(칸 이름).

**단계**

- [x] 브라우저 시험 작성·실패 확인 → 에이전트 탭(단계 6개, 한꺼번에 바꾸기, 실행 한도, 상세 기록 상태) → 답변 평가 → 프로필 카드 → 검증 명령 통과 후 커밋

**시험**: `test_agent_tab_lists_six_stages_and_llm_tab_hides_them`, `test_tool_mode_select_saves`, `test_bulk_change_updates_all_six`, `test_limits_out_of_range_shows_field_and_reason`, `test_trace_status_is_read_only`, `test_eval_run_shows_progress_and_result`, `test_agent_stage_prompt_edit_reset_history`, `test_profile_card_add_remove_and_detected_read_only`, `test_profile_bad_address_shows_field_and_reason`.

**검증**: `uv run pytest tests/test_agent_settings_browser.py tests/test_llm_settings_browser.py tests/test_setup_wizard_browser.py`와 `web` 검증 명령.

## T12. 품질 판정

선행: T9. 사용자 확인 지점 3. 개발 PC에서 로컬 Ollama로만 측정한다.

- [x] 준비: worktree에 `pst_sample` 복사, 샘플 사본으로 데이터 폴더 구축(P1 샘플 수용 시험과 같은 절차), `gemma4:e4b`·`qwen3.5:9b` 확인
- [x] 모델 비교: 두 모델 각각 `uv run mailmgr qa eval --qa-file <샘플 QA> --sample 24 --seed 1 --report <파일>`. 지표와 시간을 표로 낸다
- [x] 모델을 정하고(사용자 확인) 전체 기준선을 잰다: 샘플 QA 96문항, 이어 묻기 10개(`--followups`), 미회신 합성 메일과 그 밖의 로컬 모델 시험(`MAILMGR_TEST_LLM=1 uv run pytest tests/features/qa tests/core/test_llm_tools.py -k local`)
- [ ] 평가 기준 모델(`nvidia/nemotron-3.5-super-vl`, 외부 API, 수동)로 이미지 제외 90문항과 이어 묻기 10개의 기준선을 잰다. 채점은 로컬 `gemma4:e4b`, 한도는 로컬 기준선과 같게 둔다(2026-11-16 사용자 결정, [명세](../product-specs/agent-qa-spec.md#답변-평가))
- [ ] 기준선 숫자를 사용자에게 보이고 판정 정확·출처 정확도·문항당 시간의 합격선(기준 모델)과 개발 하한선(로컬)을 정한다. 조정자가 명세의 수용 기준에 적는다
- [x] 틀린 문항을 유형별로 나눠 원인을 찾고 프롬프트·한도·토큰 값을 조정한 뒤 다시 잰다. 조정 내용과 이유를 조정자가 설계 문서에 반영한다
- [x] 필수 세 항목(출처 없는 사실 단위 0건, 다시 검색 2회 초과 0건, 근거 없는 4문항 모름)이 100%인지 확인한다. 앞의 두 항목은 0건이다. 세 번째는 샘플 `unresolved` 4문항이 근거 있는 "미결" 답이라 빼고, 근거가 정말 없는 문항을 넣는 일은 후속 과제로 정했다(2026-11-15 사용자 결정)

**수용 기준**: 합격선을 모두 넘는다. 넘지 못한 항목이 있으면 숫자와 원인을 보고하고 사용자가 결정한다(요구사항을 낮추지 않는다).

**참고**: 개발 PC의 8GB GPU에서 문맥 32,768이 올라가지 않거나 지나치게 느리면 개발 PC 설정만 낮춰 재고 그 값을 결과에 적는다. 기본값은 바꾸지 않는다.

## T13. 문서 동기화, 전체 검증, 브라우저 확인, 회사 전달

선행: 전부. 조정자가 맡는다(개요서 HTML은 워커에 맡길 수 있다). 사용자 확인 지점 4.

- [x] 실제 코드를 확인하고 `docs/ARCHITECTURE.md`를 고친다(질문 탭의 구조·흐름·구현 상태) → `overview/index.html` 동기화([개요서 작성 규칙](../../overview/OVERVIEW_GUIDE.md))
- [x] `docs/CHANGELOG.md` Unreleased, `AGENTS.md`의 프로젝트 개요(200자 이내)와 실행 명령(`mailmgr qa eval`)
- [ ] [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에 P2 항목 추가: 사내 API로 질문 실행(도구 호출 방식, 걸린 시간), 실제 메일 평가 세트로 답변 평가, 미회신 목록, 사용자 프로필
- [x] [LLM·에이전트 참고 자료](../references/llm-agent-reference.md)에 도입한 라이브러리(LangGraph) 참고 추가. react-markdown·remark-gfm은 웹 라이브러리라 [웹앱과 실행 환경](../references/app-runtime-reference.md)에 둔다
- [ ] 전체 검증 명령, 옵트인 로컬 모델 시험, `graphify update .`
- [ ] `git diff master...p2-agent-qa`에서 시크릿과 샘플 내용 유출 확인
- [ ] 사용자 브라우저 확인(개발 PC, 샘플 사본): 질문·이어 묻기·출처 강조·구조화 조회·미회신 목록·설정
- [ ] 사용자 승인 뒤 `master` 병합(완료, `4a804c0`), 회사 전달 묶음 만들기(`make-transfer.ps1`: 번들, 화면 빌드, 설치·실행 명령과 P2 확인 항목을 담은 README)

## 진행 기록

작업이 끝날 때마다 조정자가 결과(병합 커밋, 검증 요약, 남은 문제)를 여기에 적는다.

- 2026-11-14: 문서 작성(명세, 설계, ADR-0013, 이 계획). 사용자 승인(확인 지점 1), 워커 시작.
- 2026-11-14: T1 병합(`41cb078`, 작업 커밋 `06f89ca`). 워커 전체 pytest 1130 passed·90 skipped, 병합 뒤 조정자가 `tests/core`·`tests/test_llm_settings.py`, ruff, lint-imports, mypy, 화면 lint·typecheck를 다시 돌려 통과. 실제 로컬 모델 옵트인 시험은 T12에서 돌린다.
- 2026-11-14: T4 병합(`8f59fbd`). 사용자가 워커 채팅에서 배치를 정했다(확인 지점 2): 대화 40%·출처 영역 60%, 이전 대화는 기본으로 접힌 슬라이드 창, 출처 목록과 뷰어 1:2, 출처 번호·진행 단계·과정 보기 A안, 좁은 화면 A안. 같은 채팅에서 사용자가 요청한 [공통 3줄 메일 목록](2026-11-14-outlook-mail-lists.md)(`56f7c23`)도 함께 병합했다. T10의 출처 목록은 `web/src/mail-list.tsx`의 `MailListContent`를 쓴다.
- 2026-11-14: T2 질문에 답함. `MailQuery.has_attachment`는 세 값으로 두고 메일함 API는 바꾸지 않는다. `has_attachment=False`면 `mailbox_filter`가 `None`이다(설계 문서 반영).
- 2026-11-14: T5 병합(`6a4aeca`, 작업 커밋 `f03e0d7`). 워커 전체 pytest 1132 passed·100 skipped, 병합 뒤 조정자가 뷰어 브라우저 시험과 화면 lint·typecheck·build를 다시 돌렸다. `ViewerContent`를 내보내고 `highlight` 속성과 `#find=`·`fallback=`·`file=` 주소 조각을 쓴다.
- 2026-11-14: T3 병합(`56f979e`, 작업 커밋 `7f38a14`·`e3b14a4`). 워커 전체 pytest 1184 passed·90 skipped, 병합 뒤 조정자가 qa·ingestion·store·events 시험과 ruff, lint-imports(qa 포함), mypy를 다시 돌려 통과.
- 2026-11-14: T2 병합(`fbc7cc1`, 작업 커밋 `fca9c18`·`7ca2d16`). 워커 전체 pytest 1165 passed·89 skipped. 물결 1(T1~T5)을 모두 합친 통합 브랜치에서 조정자가 전체 pytest(종료 코드 0), ruff, lint-imports, mypy를 다시 돌려 통과. OKF 심볼릭 링크 탈출 시험은 Windows 링크 생성 권한이 없어 건너뛴다. T6 시작.
- 2026-11-14: T6 질문에 답함. OKF 문서는 길 찾기로만 쓰고 근거로 등록하지 않는다(설계 문서 반영). 끝난 워커 T1~T5의 터미널·worktree·작업 브랜치를 정리했다.
- 2026-11-14: T6 병합(`56bb7a3`, 작업 커밋 `8d91b48`). 워커 전체 pytest 1295 passed·104 skipped, 로컬 모델(gemma4:e4b) 옵트인 시험 3개 통과. 병합 뒤 조정자가 qa·core 시험, ruff, lint-imports, mypy를 다시 돌려 통과. `langgraph>=1.2,<2` 추가. T7 시작.
- 2026-11-14: T7 병합(`c4d7a51`, 작업 커밋 `58311c6`·`5d856ef`·`52147a4`). codex 사용 한도로 한 번 멈췄다가 같은 워커로 이어서 끝냈다. 워커 전체 pytest 1342 passed·106 skipped, 로컬 모델(gemma4:e4b) 표준·JSON 방식 전체 실행 2개 통과. 병합 뒤 조정자가 qa·core·`tests/test_qa_llm.py`, ruff, lint-imports, mypy를 다시 돌려 통과. 계획의 시험 이름 일부는 합쳐졌다(`test_errors_map_to_code_without_message`, `test_app_runner_assembly_privacy_and_trace` 등). T8·T9 시작.
- 2026-11-14: T8 병합(`b3ad0c1`, 작업 커밋 `5e43a91`). 워커 전체 pytest 1367 passed·106 skipped. 병합 뒤 조정자가 `tests/test_qa_api.py`·qa·`tests/test_stability.py`, ruff, lint-imports, mypy를 다시 돌려 통과. 서버가 만든 러너는 `app.state.qa_runner`에 있고 T9의 평가 라우터가 같은 러너를 쓴다.
- 2026-11-14: T9 병합(`af67e2d`, 작업 커밋 `663cb9b`). `server.py` 라우터 충돌을 조정자가 합쳤다. 검토에서 평가 예약 중 문항들이 실행 상태 하나를 함께 써서 한 문항의 시간 초과가 남은 문항을 모두 실패로 만드는 문제를 찾아 조정자가 고쳤다(문항마다 새 실행 상태, `test_timeout_of_one_question_does_not_stop_next_question`). 검색 평가는 이어 묻기 문항(`type=followup`)을 건너뛴다. 이어 묻기 10개는 `pst_sample/2026-11-08_v1.0.0/qa_followups_v1.json`에 두었다(커밋하지 않음). 병합 뒤 전체 pytest 종료 코드 0, ruff, lint-imports, mypy 통과. T11 시작.
- 2026-11-14: T10 병합(작업 커밋 `7b8115c`). 워커 전체 pytest 1367 passed·126 skipped. 검토에서 화면이 `#cite-번호`만 받아 서버가 만드는 메일 출처 링크(`#cite-번호-순번`)를 버튼으로 그리지 못하는 문제를 찾았다. 워커 터미널이 끝나 있고 다시 시작이 codex 업데이트 안내에 막혀 조정자가 고쳤다(`ad848fe`, `test_each_excerpt_link_highlights_its_own_sentence`). 고친 뒤 질문 탭·검색·뷰어 브라우저 시험과 화면 lint·typecheck·build 통과. `react-markdown`·`remark-gfm` 추가.
- 2026-11-14: T11 병합(`a24b31e`, 작업 커밋 `81439de`). 워커 전체 pytest 1388 passed·122 skipped, 브라우저 17 passed. 병합 뒤 조정자가 브라우저 시험을 켠 전체 pytest, ruff, lint-imports, mypy, 화면 lint·typecheck·build를 돌렸다. 실패는 `tests/features/search/test_search_api.py::test_rewrite_timeout_does_not_remove_first_results` 1건(2초 기준에 2.05초)이며 P2 이전 커밋 `1e73e0f`에서도 6번 중 1번 실패하는 기존의 시간 민감 시험이다(P2 회귀 아님, 후속 과제). T12 시작.
- 2026-11-14: T12 진행. codex 주간 한도가 소진되어 사용자 지시로 이후 작업은 Claude 서브에이전트·claude 워커(opus 이하)와 조정자가 맡는다. codex 워커는 준비(샘플 302통 데이터 폴더)와 로컬 두 모델 24문항 비교까지 하고 중지했다(산출물은 `pst_sample/reports/t12/`, 커밋하지 않음).
- 2026-11-14: 측정에서 찾은 결함과 수정. ① `qa eval`이 검색 모델을 예열하지 않아 24문항 중 23문항이 키워드 검색만으로 돌았다(`0dae6a6`). 이 조건에서 잰 첫 비교 숫자(gemma4:e4b 답변 정확 25%, qwen3.5:9b 0%)는 쓰지 않는다. ② Gemini 3 계열은 표준 도구 호출 이력에 `thought_signature`를 요구해 두 번째 호출부터 400이 난다. 이 오류를 `tools_unsupported`로 알리고 JSON 방식을 쓰게 한다. ③ 출처 표시 뒤 마침표가 출처 없는 단위로 잡혀 답이 "일부만"으로 떨어지고 답변에 줄바꿈 찌꺼기가 남았다. ④ 빈 줄 뒤에 목록이 오는 안내 줄이 지워졌다. ⑤ 채점이 `800,000`과 `800000`을 다르게 봤다(③~⑤는 서브에이전트가 수정, 설계 문서 반영).
- 2026-11-14: 사용자 요청으로 Gemini Flash-Lite 축소 시험(12문항, RPM 15, 시간 한도 600초, 수동 시험)을 조정자가 돌렸다. 결과는 T12 보고에 적는다.
- 2026-11-15: 결함을 고친 코드(`bc9709c`)로 다시 잰 모델 비교(샘플 302통, 유형별 추출 seed 1, 기본 한도 8회·90초, 개발 PC RTX 3070 Ti 8GB). 전 문항에서 의미 검색이 동작했다. 필수 검사인 출처 없는 사실 단위와 다시 검색 2회 초과는 세 모델 모두 0건이다.

  | 모델 | 문항 | 답변 정확 | 출처 정확도 | 모름 | 실행 실패 | 평균/최대 초 | 평균 호출 |
  |---|---:|---:|---:|---:|---:|---:|---:|
  | gemma4:e4b (표준 방식) | 24 | 9 (37.5%) | 14 (58.3%) | 2 | 0 | 21.9 / 48.7 | 15.8 |
  | qwen3.5:9b (표준 방식) | 24 | 2 (8.3%) | 7 (29.2%) | 11 | 4 | 63.3 / 97.4 | 10.7 |
  | gemini-3.5-flash-lite (JSON 방식, RPM 15, 시간 한도 600초) | 12 | 4 (33.3%) | 9 (75.0%) | 1 | 2 | 33.4 / 107.1 | 9.2 |
  | gemma4:e4b, 같은 12문항 | 12 | 5 | 7 | 1 | 0 | 22.6 / 33.6 | 16.2 |
  | qwen3.5:9b, 같은 12문항 | 12 | 1 | 5 | 4 | 1 | 58.0 / 97.4 | 9.1 |

  근거 없는 문항(unresolved) 2개는 세 모델 모두 "모름"으로 끝내지 못했다. gemini-3.1-flash-lite는 12문항 중 11문항이 시간 초과 등으로 실패해 품질을 재지 못했다(원인 미확정). Gemini 측정은 사용자가 요청한 수동 시험이며 Gemini는 로컬 측정과 일부 겹쳐 돌아 시간은 참고값이다.
- 2026-11-15: gemma 오답 15문항의 원인(중복 있음): 첨부·이미지·링크 내용에 닿지 못함 6, 채점 문자열과 표기 차이 3~4, 근거를 찾고도 "명시되지 않음"으로 물러섬 4, 60자를 넘는 안내 줄 삭제 1. 답변에 내부 메일 번호가 노출되는 문제와 첨부 파일 이름으로 메일을 조회하는 도구가 없는 점을 확인했다. 기준선 모델·채점 방식·조정 범위는 사용자 결정 대기(확인 지점 3).
- 2026-11-15: 사용자 결정(확인 지점 3의 앞부분). 기준선 모델은 `gemma4:e4b`. 로컬 모델 판정 채점(판정 정확, 단계 `qa_eval_judge`)을 추가하고 합격선은 그 지표로 정한다. 96문항 기준선 전에 `qa_main` 프롬프트와 안내 줄 길이(60 → 120자)를 고쳐 24문항으로 다시 잰다. 첨부 파일 이름 조회 도구는 그 결과를 보고 정한다.
- 2026-11-15: 판정 채점·프롬프트·안내 줄을 고친 뒤(`39cdecf`) gemma4:e4b 24문항: 판정 정확 10 (41.7%), 답변 정확(문자열) 8, 출처 정확도 11 (45.8%), 모름 5, 실패 1, 평균 18.8초. 판정은 조정자가 읽은 정오와 24문항 모두 일치했다. 정확도는 이전(문자열 9)과 사실상 같다. 과정을 보니 모델이 근거를 받고 맞는 답을 쓰고도 문장 끝에 근거 번호를 붙이지 않아 답이 통째로 빠지는 경우가 주된 손실이었다. 되돌려 보내는 안내를 구체적으로 고쳐 다시 잰다.
- 2026-11-15: 되돌려 보내는 안내를 고친 뒤(`ebce039`) gemma4:e4b 24문항: 판정 정확 15 (62.5%), 답변 정확(문자열) 12, 출처 정확도 17 (70.8%), 모름 1, 실패 1, 평균 21.4초.
- 2026-11-15: **기준선**(gemma4:e4b, 커밋 `ebce039`, 기본 한도 8회·90초, 문맥 32,768, 개발 PC RTX 3070 Ti 8GB, 샘플 302통).

  | 세트 | 문항 | 판정 정확 | 답변 정확(문자열) | 출처 정확도 | 모름 | 실행 실패 | 평균 / p90 / 최대 초 | 평균 호출 |
  |---|---:|---:|---:|---:|---:|---:|---:|---:|
  | 샘플 QA | 96 | 39 (40.6%) | 26 (27.1%) | 54 (56.2%) | 17 | 0 | 21.2 / 33.4 / 54.4 | 13.5 |
  | 이어 묻기(둘째 턴) | 10 | 4 (40.0%) | 3 | 5 (50.0%) | 3 | 0 | 44.9 / - / 78.1 | 28.4 |

  필수 검사: 출처 없는 사실 단위 0건, 다시 검색 2회 초과 0건. 판정 실패 0건, 한도 도달 9문항, 키워드 검색만 사용 0문항. `unresolved` 4문항은 결과가 `unknown`인 문항이 0개이고 판정 정확은 3개다(이 유형의 정답은 "아직 미결"이라는 근거 있는 답이라 명세 기준과 맞지 않는다. 사용자 결정 대기).

  유형별 판정 정확: image_only 0/6, web_link 0/5, pdf_fact 0/3, message_file 0/2, same_attachment 1/6, vehicle_context 1/5, multi_hop 5/17, attachment_version 1/3, merged_table 2/4, noise_distractor 2/4, xlsx_fact 3/6, body_fact 5/8, docx_fact 5/8, html_attachment_fact 2/3, table_fact 5/7, english 3/4, unresolved 3/4, vehicle_code 1/1.

- 2026-11-15: 전부 틀린 4개 유형(16문항)의 원인. image_only 6: 측정 데이터에 이미지 텍스트화·해석이 돌지 않았다(측정 준비 누락). web_link 5: 본문 변환이 외부 링크 주소를 버렸다(기존 설계 결정). pdf_fact·message_file의 일부: 표의 한 행을 옮기며 칸 기호를 빼거나 칸을 건너뛴 근거 문장이 글자 비교에서 떨어졌다. 수정: 떨어진 근거 문장을 맞는 원문 줄로 바꿔 등록(`02e3d93`), 사용자 결정으로 본문 링크 주소를 `글자 (주소)` 평문으로 남김(`1ef3585`, 정규화 판 5). 측정 데이터 사본에 실제 사용처럼 등재 판정·해석을 돌리다 8GB GPU에서 이미지 모델이 30분 기다린 뒤 멈추는 결함을 찾아 고쳤다(`ff59dac`).
- 2026-11-15: **재측정**(커밋 `ff59dac`, 기준선과 같은 모델·한도·PC, 데이터는 기준선 사본에 정규화 판 5·등재 판정·해석(이미지 26, 첨부 65, 메일 296)을 더한 것).

  | 세트 | 문항 | 판정 정확 | 답변 정확(문자열) | 출처 정확도 | 모름 | 실행 실패 | 평균 / p90 / 최대 초 | 평균 호출 |
  |---|---:|---:|---:|---:|---:|---:|---:|---:|
  | 샘플 QA | 96 | 55 (57.3%) | 33 (34.4%) | 65 (67.7%) | 11 | 1 | 21.5 / 32.3 / 54.6 | 13.4 |
  | 이어 묻기(둘째 턴) | 10 | 4 (40.0%) | 2 | 5 (50.0%) | 1 | 0 | 34.5 / - / 56.8 | 21.8 |

  필수 검사 0건. 실행 실패 1건은 `llm_unavailable`(Ollama 호출 실패)이다. 기준선 대비 좋아진 문항 23, 나빠진 문항 7(multi_hop 2, docx_fact 2, same_attachment·merged_table·vehicle_context 각 1).

  유형별 판정 정확(기준선 → 재측정): web_link 0→5/5, pdf_fact 0→3/3, xlsx_fact 3→6/6, same_attachment 1→3/6, body_fact 5→7/8, table_fact 5→7/7, english 3→4/4, unresolved 3→4/4, html_attachment_fact 2→3/3, image_only 0→0/6, message_file 0→0/2, multi_hop 5→3/17, docx_fact 5→4/8, vehicle_context 1→0/5, 나머지 같음. image_only는 이미지 설명에 색·눈금 같은 세부가 없어 여전히 답하지 못한다(이미지 해석 품질 문제).
- 2026-11-15: 사용자 결정. image_only 유형은 이미지 해석 모델의 품질 문제로 보고 후속 과제로 미룬다. P2 지표는 이 유형(6문항)을 뺀 90문항으로 정리한다: 판정 정확 기준선 39 (43.3%) → 재측정 55 (61.1%), 출처 정확도 54 (60.0%) → 64 (71.1%).
- 2026-11-15: 사용자 결정. 샘플의 `unresolved` 4문항은 근거 메일이 있는 "미결" 답이므로 "모두 모른다고 답함" 필수 검사에서 빼고 판정 정확으로 채점한다(재측정 4/4). 모름 정확은 유형이 아니라 근거 메일이 없는 문항으로 계산한다. 근거가 정말 없는 문항을 평가 세트에 넣는 일은 후속 과제다.
- 2026-11-15: 사용자 결정. 합격선 측정에서 `image_only` 유형을 뺀다(명세 반영). 메인 호출 한도를 8회에서 늘려 보는 측정을 한다(12회, 시간 90초 그대로).
- 2026-11-15: 재측정에서 나빠진 7문항을 같은 조건으로 다시 돌리니 4문항이 다시 맞았다(흔들림). 반복되는 원인은 근거 확인 단계가 맞는 단위를 `unsupported`로 빼는 것이다: 근거 문장이 표의 한 행이라 열 머리글(무엇의 값인지)이 없고, 첨부에서 온 근거인데 파일 이름이 근거 확인 입력에 없어 "엑셀에 적힌", "보고서에서" 같은 주장을 확인하지 못한다. 단위 하나가 여러 사실을 묶고 근거는 일부만 인용한 경우는 올바른 거부다.
- 2026-11-15: 메인 호출 한도 12회 측정(이미지 제외 90문항, 다른 조건은 재측정과 같음). 판정 정확 52 (57.8%), 출처 정확도 64 (71.1%), p90 36.9초, 최대 72.3초. 같은 90문항의 8회 결과는 판정 55 (61.1%), 출처 64, p90 32.8초다. 한도에 닿은 문항이 8회에서도 4개뿐이라 한도를 늘려도 나아지지 않았다(좋아짐 8, 나빠짐 11은 흔들림 범위). 기본값 8회를 유지한다. 이어 묻기는 판정 4, 출처 6, 실패 1(`llm_unavailable`).
- 2026-11-15: `find_attachment`(이름 일치 → 이름 키워드 → 비슷한 이름)와 첨부 이름 색인을 넣고 90문항을 다시 쟀다(`bd50ab9`, 8회·90초, 해석 데이터에 이름 67개 색인). 판정 정확 54 (60.0%), 출처 정확도 63 (70.0%), p90 38.3초, 실패 1(`llm_unavailable`). 같은 첨부 찾기는 3→4/6이고 새 도구는 9문항에서 쓰였다(같은 첨부 6문항 중 4문항 정답). 이어 묻기는 판정 5, 출처 7. 첨부 이름 목록을 검색 순위에 더하면 샘플 96문항 MRR이 0.840에서 0.729(계수 0.25)로 떨어져 계수 0으로 두었다.
- 2026-11-15: 사용자 결정에 따라 이미지에 질문을 지시문으로 넣는 방식의 효과를 도구로 만들기 전에 확인했다(`qwen3-vl:8b-instruct`, 온도 0, 이미지 문항 6개의 해당 메일 내용 이미지). ① "확인할 수 없으면 '확인할 수 없음'" 지시 + 원래 질문: 3/6(나머지 3개는 바로 거절). ② 거절 지시 없는 "자세히 보고 한 문장으로": 거절했던 3개를 모두 맞혔지만, 관련 없는 이미지에 같은 질문을 하면 5개 중 2개에서 답을 지어냈다(다른 그래프의 주황 곡선, 다른 사진의 부품 3개). ③ "대상이 이 이미지에 없으면 '이 이미지에 없음'" + 원래 질문: 2/6(질문의 "4/14 메일의" 같은 메일 문맥 때문에 거절). ④ ③의 지시 + 이미지 내용만 묻는 짧은 질문: 5/6이고, 관련 없는 이미지 5개에는 모두 "이 이미지에 없음"이었다. 호출당 0.3~1초(모델이 올라간 뒤). 결론: 도구로 만들면 메인 에이전트가 메일 문맥을 뺀 이미지 내용 질문을 넘기고 ④의 지시를 쓴다. 미리 만든 일반 설명은 0/6이었다.
- 2026-11-16: `master` 병합(`4a804c0`)을 확인하고 체크 상태를 진행 기록에 맞췄다. 계획 상태는 `in-progress`로 둔다. 남은 일: 판정 정확·출처 정확도·문항당 시간의 합격선 결정(확인 지점 3), [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에 P2 항목 추가, 회사 전달 묶음. T13의 검증·브라우저 확인 항목은 기록이 없어 체크하지 않았다.
- 2026-11-16: 사용자 결정. 최종 시스템의 평가 기준 모델을 `nvidia/nemotron-3.5-super-vl`(회사 PC의 사내 API와 같은 모델)로 바꾼다. 개발 중 측정은 계속 로컬 `gemma4:e4b`로 하고, 로컬 값은 회귀를 막는 하한선으로 쓴다. 합격선은 기준 모델로 기준선을 잰 뒤 정한다(T12에 측정 항목을 더했다). 채점(`qa_eval_judge`)은 로컬 `gemma4:e4b`로 고정한다.
- 2026-11-17: **기준 모델 측정**(`nvidia/nemotron-3.5-super-vl-120b-a12b`, NVIDIA API, 수동, 1회). 조건: 데이터 `data-v3`(로컬 재측정과 같음), 이미지 제외 90문항, 질문 일곱 단계 모두 기준 모델, 메인만 생각 켬(출력 8,192), 나머지 생각 끔, 한도 8회·90초, RPM 30, 채점 로컬 `gemma4:e4b`. 첫 실행은 10문항 뒤 개발 PC RAM 부족으로 Claude Code가 끊었고 `--resume`으로 이어 끝냈다(채점용 Ollama 커밋 약 9.5GB, 모델 프로세스 약 8.7GB).

  | 모델 | 문항 | 판정 정확 | 답변 정확(문자열) | 출처 정확도 | 모름 | 실행 실패 | 평균 / p90 / 최대 초 | 평균 호출 |
  |---|---:|---:|---:|---:|---:|---:|---:|---:|
  | nemotron-3.5-super-vl | 90 | 66 (73.3%) | 53 (58.9%) | 76 (84.4%) | 0 | 10 | 35.6 / 83.1 / 90.2 | 9.1 |
  | gemma4:e4b(로컬 기준선, 참고) | 90 | 52~55 | - | 63~64 | - | 1 | 약 21 / 32.8~38.3 / - | 약 13 |

  필수 검사 0건. 실패 10문항은 모두 API 쪽이다: `llm_unavailable` 8(그중 7문항은 90초 한도에서 끝남), `rate_limited` 2(12초). 유형은 multi_hop 3, vehicle_context 3, message_file 2, noise_distractor 1, same_attachment 1. 실패를 뺀 80문항의 판정 정확은 66 (82.5%)이다. 산출물은 `pst_sample/reports/t12/nemotron-90.*`(커밋하지 않음).
- 2026-11-17: **기준 모델 실패 문항 재측정.** 시간 한도를 120초로 올려 실패 10문항을 다시 돌렸다. 1문항(QA-S11-02)은 30.5초에 정답, 나머지 9문항은 NVIDIA 429로 바로 실패했다(분당 3~8건에도 429). 그래서 질문 에이전트가 429를 받으면 1분(또는 `Retry-After`) 뒤 최대 5번 다시 보내고 서버 대기는 실행 시간에서 빼도록 바꿨다([LLM 게이트웨이 설계](../design-docs/llm-gateway-design.md)). 다시 돌린 9문항은 429 43번을 기다려 8문항이 답했고(서버 대기 포함 142~599초), QA-P05-01은 `qa_reader`의 서버 오류(`OpenAIAPIError`)로 `llm_unavailable`이었다. 합친 90문항(120초 기준): 판정 정확 72 (80.0%), 답변 정확 57 (63.3%), 출처 정확도 84 (93.3%), 모름 0, 실패 1, 필수 검사 0건. 산출물 `nemotron-retry10.*`, `nemotron-retry9b.*`(커밋하지 않음).
