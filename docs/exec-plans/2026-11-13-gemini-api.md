---
type: Execution Plan
title: Gemini API 연결과 전송 설정 정리
description: Gemini 연결 추가와 회사 메일 차단 옵션 제거 및 검증
status: completed
---

# Gemini API 연결과 전송 설정 정리

**목표:** [LLM 설정 요구사항](../product-specs/llm-settings-spec.md)에 따라 Gemini 연결을 제공한다.

**구조:** Google의 OpenAI 호환 API를 기존 ChatOpenAI와 모델 조회 경로로 호출한다. 별도 SDK는 추가하지 않는다. 설정은 YAML, 키는 기존 Windows 자격 증명 관리자를 사용한다. 후속 사용자 결정에 따라 회사 메일 차단 옵션·검사를 제거하고 모든 연결을 같은 방식으로 호출한다([ADR-0012](../design-docs/adr/0012-network-managed-api-access.md)).

- [x] `tests/core/test_llm.py`, `tests/test_llm_settings.py`에 Gemini 호출·저장 테스트와 회사 메일 차단 제거 회귀 테스트를 추가하고 실패 후 성공을 확인한다.
- [x] `core/llm/config.py`, `core/config/models.py`, `app/build/api.py`에 `gemini` 종류를 추가하고 `core/llm/gateway.py`에서 OpenAI 호출을 재사용한다. xhigh/max는 high로 매핑한다.
- [x] `web/src/llm-settings.tsx`에서 Gemini 선택 시 기본 주소를 채우고 회사 메일 허용·차단 UI를 제거한다. 브라우저 테스트로 선택·저장·단계 적용을 확인한다.
- [x] 구조 문서·HTML·참고 자료를 동기화하고 pytest, Ruff, import-linter, mypy, 웹 lint/typecheck/build 및 diff를 확인한다.

검토 초점: 이전 `allowed` 설정의 무시, 저장 후 재로딩, 모델 조회 인증, JSON·이미지 입력, 기존 연결 수정 후 방식 전환.

## 검증 결과

- 추가 테스트는 구현 전 Gemini 종류 미지원으로 실패했고 구현 후 8개가 통과했다. 모델 조회는 HTTP 가짜 응답으로 URL·인증·정렬을 검증한다.
- 차단 옵션 제거 후 `uv run pytest`: 845 passed, 81 skipped(130.96초). 옵트인인 Outlook·로컬 LLM·임베딩·스케줄러 등의 실제 환경 시험은 실행하지 않았다. 후속 보강한 옛 YAML의 빈 `allowed` 호환 테스트를 포함한 회사 메일·설정 테스트 4개도 통과했다.
- 차단 옵션 제거 후 `MAILMGR_TEST_BROWSER=1 uv run pytest tests/test_llm_settings_browser.py`: 1 passed. 회사 메일 체크박스 제거, Gemini 선택·모델 시험·저장·단계 적용·새로고침 후 유지를 확인했고 `.pytest_cache/gemini-settings.png`에서 허용·차단 표시 제거를 시각 확인했다.
- Ruff check/format, import-linter(3개 계약), mypy(147개 소스), 웹 lint/typecheck/build 통과. Markdown 로컬 링크·OKF frontmatter·git diff 공백 검사를 통과했다.
- 실제 Gemini 키로 Google 서버를 호출하는 시험은 실행하지 않았다. 사용자는 설정 화면에서 본인의 키로 연결 시험을 수행한다.
- 이미지·첨부 × 모든 연결 방식의 수용 테스트 8개가 가짜 제공자로 성공했다. 새 연결 저장과 기존 연결 재저장에서는 `allowed`를 기록하지 않고 기존 파일의 값은 호출에 영향을 주지 않는다. 별도 코드 검토에서 실질적 회귀는 없었으며 구조 문서의 잔여 차단 기록 표현을 정리했다.
