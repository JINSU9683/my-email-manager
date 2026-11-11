---
type: Execution Plan
title: LLM 모델 목록과 적재 중 연결 설정
description: 단계 모델을 목록(템플릿)에서 고르게 하고, 적재 중에도 연결 시험·새 연결·모델 추가를 허용하며, 거부 이유를 화면에 보인다
status: completed
---

# LLM 모델 목록과 적재 중 연결 설정

2026-11-12 회사 PC 피드백. 요구사항 원본은 [LLM 연결과 단계별 설정](../product-specs/llm-settings-spec.md)이다.

## 배경(조사 결과)

- 회사 PC에서 사내 API 연결을 저장·시험하면 409가 난다. `app/build/api.py`의 `require_idle()`이 빌드 상태 `running`·`queued`·`paused`면 막는데, 화면을 쓰는 동안 적재가 `user_active`로 자동 일시정지되므로 화면에서 설정하는 동안 늘 막힌다. 정규화 판 3(앵커 서명)으로 전체 재정규화가 돌고 있어 더 오래 막힌다.
- 연결 이름 규칙(`^[\w-]{1,64}$`)을 어기면 FastAPI가 422와 목록형 `detail`을 돌려주고, `web/src/http.ts`는 문자열이 아닌 `detail`을 "입력과 서버 연결을 확인하세요."로 바꿔 진짜 이유를 가린다.
- 단계 화면(`web/src/llm-settings.tsx`의 `Stages`)은 연결 select와 모델 이름 자유 입력이다. 사용자는 모델을 목록에 "추가"해 두고 단계에서 골라 쓰기를 원한다.

## 결정

1. **모델 목록 표** `llm_model`(`core.llm` 다음 마이그레이션): `id INTEGER PRIMARY KEY`, `endpoint TEXT NOT NULL REFERENCES llm_endpoint(name)`, `model TEXT NOT NULL`, `created_at TEXT NOT NULL`, `UNIQUE(endpoint, model)`. 마이그레이션에서 `llm_stage`의 기존 (endpoint, model) 쌍을 모두 넣는다(기본 모델과 사용자가 바꾼 모델이 템플릿으로 남는다). 기본 단계를 새로 넣는 경로(새 DB, 기본 단계 추가 마이그레이션)도 그 쌍을 목록에 넣는다(`INSERT OR IGNORE`).
2. **API** (`app/llm_api.py` 또는 같은 계층의 새 라우터, 접두 `/api/llm/models`)
   - `GET /api/llm/models` → `{items: [{id, endpoint, model, used_by: [stage...], company_mail: bool}]}`
   - `POST /api/llm/models` `{endpoint, model}` → 등록된 연결이어야 함(아니면 400 "등록된 연결을 선택하세요"), 모델 1~200자, 중복이면 기존 항목을 그대로 돌려줌. **적재 중에도 허용.**
   - `DELETE /api/llm/models/{id}` → 단계가 쓰면 409 "이 모델을 쓰는 단계: 등재 판정, …". 아니면 삭제. **적재 중에도 허용.**
   - 단계 저장(`PUT /api/llm/stages/{stage}`)은 지금처럼 endpoint·model 값을 받는다(호환 유지). 저장한 쌍이 목록에 없으면 목록에 넣는다(`INSERT OR IGNORE`).
3. **적재 중 허용 범위** (`app/build/api.py`)
   - `POST /llm/endpoints/test`, `POST /llm/endpoints/{name}/test`: `require_idle` 제거(설정을 바꾸지 않음). ollama 시험 결과 설정(`setup.ollama_tested`) 기록도 막지 않는다.
   - `POST /llm/endpoints`(저장): 그 이름을 쓰는 단계가 없으면 적재 중에도 허용. 쓰는 단계가 있으면 409.
   - 단계 변경·되돌리기는 계속 `require_idle`.
   - 409 문구: "적재가 진행 중이거나 일시정지 상태라 단계 설정을 바꿀 수 없습니다. 상단 상태 배지에서 '지금 재개'로 적재를 끝낸 뒤 다시 시도하세요." (연결 저장은 "이 연결을 쓰는 단계(…)가 있어 …"로 단계 이름을 보인다)
4. **거부 이유 표시** (`web/src/http.ts`): `detail`이 FastAPI 검증 오류 목록이면 칸 이름을 한국어로 바꿔(`name`→이름, `base_url`→주소, `model`→모델, `kind`→방식, `endpoint`→연결, `api_key`→API 키) `칸: 이유`로 잇는다. 연결 이름 패턴 불일치는 "이름: 글자·숫자·_·-만 64자까지 쓸 수 있습니다". 그 밖은 pydantic `msg`를 그대로 붙인다. `detail`이 없으면 `요청이 거부되었습니다(HTTP 상태코드)`.
5. **화면** (`web/src/llm-settings.tsx`)
   - "모델 목록" 영역(연결 영역과 단계 영역 사이 또는 단계 영역 위): 항목 줄마다 `연결 / 모델`, 회사 메일 차단 표시, 쓰는 단계 이름, [연결 시험] [삭제](단계가 쓰면 삭제 비활성). 아래에 추가 폼: 연결 select + 모델 이름 입력 + [추가]. 연결을 저장하면 목록 연결 select도 새로 읽는다.
   - 단계 영역: "단계 연결" select와 "단계 모델" 입력을 **하나의 "모델" select**(목록 항목 `연결 / 모델`)로 바꾼다. 현재 단계 값이 목록에 없으면 `(목록에 없음) 연결 / 모델` 옵션으로 보여 준다. 추론 수준·프롬프트는 그대로.
   - 모델 목록을 바꾸면 단계 영역 select가 새 목록을 보인다(revision 공유).
6. 초기 구축 마법사의 `Connections` 공유는 그대로 둔다.

## 체크리스트

- [x] 마이그레이션·저장 함수와 단위 시험(기존 단계 쌍 시드, 중복 무시, 새 DB 기본 쌍)
- [x] 모델 목록 API와 시험(추가·중복·없는 연결 400·사용 중 삭제 409·적재 중 허용)
- [x] 적재 중 허용 범위 변경과 시험(일시정지 빌드가 있을 때 연결 시험·안 쓰는 연결 저장 성공, 쓰는 연결 저장·단계 저장 409와 문구)
- [x] `http.ts` 검증 오류 표시와 시험(가능하면 기존 브라우저/화면 시험 방식, 아니면 함수 단위)
- [x] 화면: 모델 목록 영역, 단계 모델 select
- [x] 자동 시험은 가짜 게이트웨이·로컬 모델만
- [x] ARCHITECTURE·개요서·CHANGELOG 동기화, 전체 검증(pytest, ruff, mypy, lint-imports, web lint·typecheck·build)

## 수용 기준

명세의 수용 기준 중 2026-11-12에 더한 세 항목과 같다.

## 결과

2026-11-12 구현(Orca 워커 없이 조정자 직접 구현, 사용자 지시).

- `core.llm` 6번 마이그레이션 `llm_model`과 `add_model`·`list_models`·`delete_model`·`sync_stage_models`. 시작할 때(`ensure_default_llm`)와 단계 저장 때 단계가 쓰는 쌍을 목록에 넣는다.
- API `GET/POST /api/llm/models`, `DELETE /api/llm/models/{id}`(쓰는 단계가 있으면 409와 단계 이름). 연결 시험 두 경로의 `require_idle` 제거, 연결 저장은 단계가 쓰는 연결일 때만 적재 중 409. 409 문구에 '지금 재개' 안내.
- 화면: "모델 목록" 카드(연결 시험·삭제·추가), 단계의 연결 select + 모델 입력을 "단계 모델" select 하나로 교체. 모델 목록이 바뀌어도 고치던 단계 내용은 유지한다. `http.ts`가 422 칸별 오류를 `칸: 이유`로 보인다.

| 수용 기준 | 시험 | 결과 |
|---|---|---|
| 모델 목록 시드·추가·사용 중 삭제 거부, 단계에서 목록으로 선택 | `tests/test_llm_settings.py::test_model_list_seeds_defaults_adds_and_protects_used_entries`, `test_legacy_prompt_migration_preserves_edits_and_runs_once`, 브라우저 `test_llm_settings_browser.py`(옵트인) | 통과 |
| 일시정지 적재 중 연결 시험·연결 저장·모델 추가·단계 저장 성공(후속 변경 반영) | `tests/test_llm_settings.py::test_paused_build_allows_connection_model_and_stage_changes` | 통과 |
| 연결 이름 `gpt-4.1` 거부 시 칸·이유 표시 | 브라우저 `test_llm_settings_browser.py`(`MAILMGR_TEST_BROWSER=1`) | 통과 |

검증: `uv run pytest` 전체 통과, ruff·format·mypy·lint-imports 통과, `npm run lint`·`typecheck`·`build` 통과.

### 후속(2026-11-12 회사 PC 피드백)

단계 저장도 적재가 일시정지된 동안 409로 막혀 모델을 바꾸지 못했다. 화면을 쓰는 동안 적재는 늘 자동 일시정지되므로 "적재가 끝난 뒤에만 단계 변경"은 실제로 쓸 수 없는 규칙이었다. 게이트웨이가 호출마다 단계·연결을 다시 읽고(`core/llm/gateway.py`) 결과마다 모델·프롬프트 버전을 `ai_run`에 남기므로, 단계 변경과 단계가 쓰는 연결의 수정도 적재 중에 허용했다(다음 호출부터 적용). 시험: `tests/test_llm_settings.py::test_paused_build_allows_connection_model_and_stage_changes`.
