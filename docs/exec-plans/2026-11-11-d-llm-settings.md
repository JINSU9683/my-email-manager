---
type: Execution Plan
title: 묶음 D 이미지 요약과 LLM 단계 설정 탭
description: 이미지 해석 뒤 100자 요약 단계, 설정의 LLM 단계 탭(연결 시험·단계별 모델·프롬프트 관리)
status: completed
---

# 묶음 D 이미지 요약과 LLM 단계 설정 탭

2026-11-11 피드백 중 LLM 묶음이다. [LLM 연결과 단계별 설정](../product-specs/llm-settings-spec.md)의 P2 설정 탭을 앞당겨 구현한다. 요구사항은 그 명세와 [첨부](../product-specs/attachment-spec.md) 명세가 원본이다.

## 배경(조사 결과)

- 이미지 해석(`image_text`, 기본 `qwen3-vl:8b-instruct`)은 그림 속 글자 전체와 1~2문장 설명만 만든다. 이미지 요약은 없다. 메일 100자 요약은 이미 있다.
- 단계 설정은 DB `llm_stage`(endpoint·모델·시스템 프롬프트)에 있지만 바꾸는 API·화면이 없다. 이미지 해석 프롬프트(`VISION_PROMPT`)·첨부 설명·질의 변환·평가 질문 프롬프트는 코드 상수다.
- 연결 등록·시험 API(`/llm/endpoints`, `/llm/endpoints/{name}/test`)는 있지만 화면은 초기 구축 마법사 3단계에만 있다. API 키는 Windows 자격 증명 관리자에 있다.

## 결정

- 이미지 해석 다음에 "이미지 요약" 단계(`image_summary`)를 둔다. 기본 모델은 로컬 범용 모델(`gemma4:e4b`), 해석 원문은 그대로 두고 100자 이내 요약을 따로 저장한다. 뷰어 첨부·이미지 카드에 한 줄로 보이고 검색 색인 텍스트에 넣는다. 해석 시간대 규칙을 따른다.
- 설정에 "LLM 단계" 하위 탭을 만든다.
  - 연결: 주소·종류·허용 데이터 등급·API 키·모델 이름 입력, "연결 시험"(짧은 문장 전송 → 응답·소요 시간·오류 표시)과 "저장"을 분리. API 키는 가리지 않고 보인다.
  - 단계: 단계마다 연결·모델·프롬프트. 프롬프트 수정, 기본값 되돌리기, 변경 이력. 모든 단계 프롬프트(이미지 해석 포함)를 DB로 옮긴다.
  - 결과에는 프롬프트 버전을 기록해 바뀐 프롬프트의 결과와 이전 결과를 구분한다.

## 체크리스트

- [x] 명세·보안 반영 확인: LLM 설정(설정 탭 앞당김, 프롬프트 버전, API 키 표시), 첨부(이미지 요약), SECURITY(로컬 화면 키 표시)
- [x] 이미지 요약 단계: 단계 행 추가 마이그레이션, 해석 작업 연결, 저장·색인·뷰어 표시, 로컬 LLM 옵트인 시험
- [x] 프롬프트 DB 이전: 모든 상수 프롬프트를 단계 기본값으로 등록, 실행 시 DB 값 사용, 프롬프트 버전 기록(`ai_run` 또는 결과 행)
- [x] 단계 설정 API: 단계 목록·수정·기본값 되돌리기·이력
- [x] 연결 API 보강: 키 조회(로컬 화면용), 모델 이름 지정 연결 시험, codex 연결 시험 처리 여부 표시
- [x] 설정 "LLM 단계" 탭 화면(연결·단계 두 영역), 초기 구축 마법사와 연결 컴포넌트 공유
- [x] 자동 시험은 로컬 모델(Ollama)·가짜 게이트웨이만, 외부 API는 수동 연결 시험에서만
- [x] ARCHITECTURE·개요서·CHANGELOG 동기화, 전체 검증

## 수용 기준

- 이미지 해석이 끝난 이미지마다 100자 이내 요약이 생기고, 뷰어 카드와 검색(요약 속 단어)에서 쓰인다.
- 설정에서 모델 이름을 넣고 연결 시험을 누르면 응답 또는 오류와 소요 시간이 보이고, 저장하지 않으면 실제 단계에 반영되지 않는다.
- 단계 프롬프트를 고치면 다음 실행부터 쓰이고, 기본값 되돌리기로 원래 프롬프트가 복원되며, 결과에 쓰인 프롬프트 버전이 남는다.
- 허용 데이터 등급 차단은 화면에서 바꾼 연결·모델에도 그대로 적용된다.

## 결과

2026-11-12 현재 작업 트리에서 구현했다. 커밋과 사용자 서버(127.0.0.1:8765) 재시작은 조정자 검토 뒤 진행한다. 시험 서버는 운영 서버와 다른 임의의 로컬 포트를 사용했다.

### 구현과 검토

- `core.llm` 5번 마이그레이션으로 이미지 요약 단계와 재시도 프롬프트·단계 변경 이력 표를 더했다. `interpretation` 3번은 원문을 보존하는 이미지 요약 표다. `ai_run`의 기존 프롬프트 버전 기록을 그대로 결과 참조에 연결했다.
- 일곱 단계의 기본 지시문을 `app/llm_defaults.py`에 모았다. 이전 DB의 빈 지시문을 한 번 채우며, 편집한 모델·지시문·버전과 이후 의도적으로 비운 지시문은 보존한다. 날짜 같은 질의 변환 자료는 사용자 메시지로 별도 전달한다.
- 프롬프트 복원은 시스템·재시도 지시문을 복원하고 연결·모델 선택은 유지한다. 변경 전후 전체 설정을 같은 트랜잭션으로 기록해 모델 변경도 이력으로 추적한다.
- 가짜 게이트웨이의 연결 시험도 모델 이름·응답·소요 시간을 확인한다. 저장 전 시험은 메모리 키만 쓰고 DB·자격 증명 관리자에 저장하지 않는다. 저장된 키 조회는 로컬 Host·Origin 검사와 `Cache-Control: no-store`를 적용한다. 시험 응답에 반사된 키는 길이 제한 전에 제거한다.
- 작성자 자체 검토로 명세·프로젝트 규칙과 diff를 비교했다. 긴 키 반사·자격 증명 조회 실패·잘못된 Codex 허용 등급을 회귀 시험으로 확인하고 수정했다. 작업 지시의 단독 수행 조건에 따라 별도 검토 에이전트는 사용하지 않았다.

### 수용 기준별 증거

| 수용 기준 | 시험 | 결과 |
|---|---|---|
| 이미지 100자 요약, 원문 보존, 기존 이미지의 다음 시간대 처리, 카드·검색 사용 | `tests/features/interpretation/test_image_summary.py::test_existing_reading_summarized_next_window_preserves_original_and_indexes` | 통과: 시간대 밖은 보류, 다음 시간대에 요약·버전 저장, 뷰어 메타데이터·요약에만 있는 단어의 실제 키워드 검색·벡터 입력 확인 |
| 잘못된 이미지 요약의 길이·형식 검증 | 같은 파일의 `test_invalid_image_summary_is_failed_without_overwriting_reading` | 3개 통과: 101자·여러 줄·빈 응답은 3회 후 실패, 원문 유지 |
| 공유 이미지 한 번 처리 | `tests/features/interpretation/test_recent.py::test_shared_images_vision_before_descriptions_and_mails` | 통과: 비전 → 이미지 요약 → 첨부 설명 → 두 메일 순서 |
| 모델 지정 연결 시험과 저장 분리 | `tests/test_llm_settings.py::test_draft_connection_test_does_not_save_and_redacts_keys` | 통과: 지정 모델 전달, 응답·소요 시간, 저장 전 연결 없음, 키 반사 제거 |
| 오류와 소요 시간 표시 | 같은 파일의 `test_saved_connection_error_reports_elapsed_without_exposing_key` | 통과: 자격 증명 오류도 안전한 오류·소요 시간 반환 |
| 프롬프트 수정·복원·버전 | 같은 파일의 `test_stage_edit_reset_history_and_execution_version` | 통과: 실제 비전 서비스 경로가 편집한 DB 지시문·모델을 사용, 실행 버전·복원·전후 이력 확인 |
| 기존 DB와 사용자 편집 보존 | 같은 파일의 `test_legacy_prompt_migration_preserves_edits_and_runs_once` | 통과: 이전 스키마에서 단계 추가·빈 프롬프트 이전, 사용자 설정 보존, 재실행 멱등성 |
| 질의 변환·평가 질문·메일 재시도도 DB 지시문 사용 | `tests/test_llm_settings.py::test_query_rewrite_uses_database_prompt_and_separate_date`, `tests/features/search/test_evaluation.py::test_evaluation_candidates_use_database_prompt`, `tests/core/test_llm_retry.py::test_retry_instruction_is_used_after_first_validation_failure` | 모두 통과: 실제 각 서비스 경로의 메시지·실행 버전 확인 |
| 화면에서 연결·모델을 바꾼 뒤 데이터 등급 차단 | `test_draft_connection_test_does_not_save_and_redacts_keys`, `tests/core/test_llm.py::test_codex_company_mail_is_blocked_even_if_configuration_allows_it` | 통과: 단계 수정 API 뒤 모델을 만들기 전에 회사 메일 차단·기록, Codex는 잘못된 설정도 차단 |
| 공유 연결 UI·설정·뷰어 카드 | `tests/test_llm_settings_browser.py::test_llm_settings_draft_prompt_history_and_shared_wizard` | 브라우저 옵트인 통과: 키 평문 조회·저장 전 시험·프롬프트 편집/복원/이력·마법사 공유·인라인 이미지 카드·640px 레이아웃 |
| 실제 로컬 모델 이미지 요약 | `tests/features/interpretation/test_image_summary.py::test_local_smallest_generative_model_image_summary` | LLM 옵트인 통과: 설치된 생성 모델 중 가장 작은 `deepseek-r1:7b`(4.68GB)로 합성 자료의 100자 제한·10kHz 수치 확인 |

### 화면 증거와 제한

- 설정 데스크톱: `.pytest_cache/d-llm-settings.png` — 연결·단계 두 영역, 합성 키 표시, 시험 응답, 펼친 변경 이력.
- 마법사 공유 화면: `.pytest_cache/d-llm-wizard.png`.
- 이미지 카드: `.pytest_cache/d-image-summary.png` — 합성 API 응답의 인라인 이미지에도 한 줄 요약 표시.
- 모바일: `.pytest_cache/d-llm-mobile.png` — 640px에서 두 영역이 세로로 배치되며 가로 넘침 없음.
- `MAILMGR_TEST_BROWSER=1`과 선택한 이미지 요약 시험에 한해 `MAILMGR_TEST_LLM=1`을 실행했다. Outlook·Office·실제 임베딩·스케줄러 등 나머지 옵트인은 실행하지 않았다. 실제 회사 메일과 외부 API·`codex exec`는 호출하지 않았다.
- 기본 `gemma4:e4b` 이미지 요약 품질과 실제 사내/외부/Codex 연결 시험은 수동·회사 PC 검증으로 남는다. 프롬프트 편집의 결과는 이후 처리할 항목부터 적용되고 기존 결과는 당시 버전을 유지한다.
- 의존성·lock 파일 변경은 없다. 편집 범위 밖에는 요청한 검증의 생성물만 있다: `.pytest_cache` 로그·캡처, 무시되는 `web/dist` 빌드, `graphify-out` 그래프·백업과 도구 캐시. Git 추적 변경은 지정된 디렉터리 안에 있다.

### 최종 검증

| 명령 | 종료 코드 | 결과 |
|---|---|---|
| `uv run pytest` | 0 | **763 passed, 41 skipped**, 233.40초. `.pytest_cache/d-pytest-final.log` |
| `uv run ruff check .` | 0 | All checks passed |
| `uv run ruff format --check .` | 0 | 239 files already formatted |
| `uv run lint-imports` | 0 | 3 kept, 0 broken; 219 files, 923 dependencies |
| `uv run mypy` | 0 | 137 source files, 오류 없음 |
| `cd web && npm run lint` | 0 | oxlint 통과 |
| `cd web && npm run typecheck` | 0 | TypeScript 통과 |
| `cd web && npm run build` | 0 | Vite 27 modules, 빌드 완료 |
| `graphify update .` | 0 | 3,875 nodes, 11,509 edges, 197 communities. `.pytest_cache/d-graphify.log` |
| `MAILMGR_TEST_BROWSER=1 uv run pytest tests/test_llm_settings_browser.py` | 0 | 1 passed, 3.73초. `.pytest_cache/d-browser-final.log` |
| `MAILMGR_TEST_LLM=1 uv run pytest tests/features/interpretation/test_image_summary.py::test_local_smallest_generative_model_image_summary` | 0 | 1 passed. `.pytest_cache/d-local-llm.log` |
| `git diff --check`·문서 검사·시크릿 패턴 검사 | 0 | 공백 오류·깨진 상대 링크·실제 키 형식 탐지 없음; 변경 문서 3개의 OKF frontmatter와 개요서 로컬 리소스 확인 |

`graphify`의 심볼 없는 11개 파일과 커뮤니티 이름 갱신 안내는 경고다. 외부 LLM을 쓰는 `graphify label`은 실행하지 않았다. 전체 시험의 41개 건너뜀은 기존 옵트인·환경 조건에 따른 것이며, 이미지 요약 LLM·설정 브라우저 시험은 위의 별도 실행으로 검증했다.

### 변경 파일

```text
docs/ARCHITECTURE.md
docs/CHANGELOG.md
docs/exec-plans/2026-11-11-d-llm-settings.md
overview/index.html
src/mailmgr/app/assembly.py
src/mailmgr/app/build/api.py
src/mailmgr/app/llm_api.py
src/mailmgr/app/llm_defaults.py
src/mailmgr/app/search_runtime.py
src/mailmgr/app/server.py
src/mailmgr/core/llm/config.py
src/mailmgr/core/llm/gateway.py
src/mailmgr/features/interpretation/domain/rules.py
src/mailmgr/features/interpretation/recent.py
src/mailmgr/features/interpretation/schema.py
src/mailmgr/features/interpretation/service.py
src/mailmgr/features/search/domain/query.py
src/mailmgr/features/search/evaluation.py
src/mailmgr/features/search/service.py
src/mailmgr/features/viewer/service.py
tests/core/test_llm.py
tests/core/test_llm_retry.py
tests/features/interpretation/test_image_summary.py
tests/features/interpretation/test_interpretation.py
tests/features/interpretation/test_recent.py
tests/features/search/test_evaluation.py
tests/test_build.py
tests/test_llm_settings.py
tests/test_llm_settings_browser.py
web/src/build.tsx
web/src/http.ts
web/src/index.css
web/src/llm-settings.tsx
web/src/viewer.tsx
```
