---
type: Execution Plan
title: LLM 연결 모델 탐색·연결 삭제·단계 토큰 설정·입력 길이 맞춤
description: 연결 시험으로 모델 목록을 받아 모델별로 시험·저장하고, 연결 삭제, 단계의 연결→모델 선택과 토큰 값, 사내 API 문맥 길이 초과 방지
status: completed
---

# LLM 연결 모델 탐색·연결 삭제·단계 토큰 설정·입력 길이 맞춤

2026-11-12 회사 PC 피드백. 요구사항 원본은 [LLM 연결과 단계별 설정](../product-specs/llm-settings-spec.md)이고, 앞선 [모델 목록 계획](2026-11-12-llm-model-list.md)을 잇는다.

## 배경(조사 결과)

- 회사 API로 단계를 돌리자 "Token indices sequence length is longer than the specified maximum sequence length for this model (17483>8192)"로 호출이 실패했다. 각 단계는 입력을 글자 수로만 자른다(첨부 설명 12,000자 `description_prompt`, 메일 해석 본문 6,000자, 등재 판정 본문 1,500자, 평가 질문 메일당 1,200자×최대 20통). 로컬 Ollama는 `num_ctx`(8192)를 넘는 입력을 스스로 잘라 오류가 없었지만, OpenAI 호환 사내 API에는 `num_ctx`가 전달되지 않고 그대로 거부된다. 사내 모델 토크나이저는 한국어 1글자가 약 1.4~1.5토큰이라 12,000자가 약 17,000토큰이 된다.
- 연결 시험은 모델 이름을 먼저 알아야 했고, 연결 삭제 API·버튼이 없었다. 단계 화면에서 토큰 값(`max_tokens`·`num_ctx`)을 바꿀 수 없었다.

## 결정

1. **입력 길이 맞춤**(`core/llm/gateway.py`): `invoke(..., fit=)`를 더한다. `fit(limit)`은 변하는 내용(문서·본문)을 `limit`자 이내로 자른 메시지를 돌려준다. 로컬 Ollama(`ollama`·localhost)는 지금처럼 단계 자체 상한만 쓴다. 그 밖의 연결은 `limit = (num_ctx − max_tokens − 256 − 시스템 프롬프트 글자×1.5) ÷ 1.5`(최소 500자)로 시작한다. 호출이 길이 초과로 실패하면 오류 문구에서 요청·한도 토큰 수를 읽어(`(17483>8192)`, vLLM "maximum context length is N … requested M", TGI "must be <= N. Given: M") 그 비율로 줄여 다음 시도에 쓰고, 숫자를 못 읽으면 절반으로 줄인다. `fit`을 쓰는 곳: 첨부 설명, 이미지 요약, 메일 해석, 등재 판정. 평가 질문은 로컬 LLM만 허용하므로 쓰지 않는다.
2. **모델 탐색**: `LlmGateway.list_models(ep)`(OpenAI 호환은 `/models`, 로컬 Ollama는 `/v1/models`, Claude 방식은 Anthropic 모델 목록, Codex는 미지원). API `POST /api/llm/endpoints/discover`(작성 중 연결)·`POST /api/llm/endpoints/{name}/discover`(저장된 연결) → `{ok, seconds, detail, models, listing_supported}`. 모델별 시험은 기존 `/llm/endpoints/test`·`/llm/endpoints/{name}/test`.
3. **저장**: `POST /api/llm/endpoints`에 `models`(성공한 모델 이름 목록)를 받아 모델 목록에 넣는다.
4. **삭제**: `DELETE /api/llm/endpoints/{name}`. 단계가 쓰면 409(단계 이름), `ollama`는 400. 모델 목록 항목과 자격 증명도 지운다.
5. **단계 화면**: "단계 연결" 선택 → "단계 모델" 선택(그 연결의 모델 목록). "출력 최대 토큰"·"문맥 길이(토큰)" 숫자 칸. API는 `max_tokens`(16~262,144)·`num_ctx`(512~2,000,000)를 받고 `max_tokens < num_ctx`를 검사한다.
6. 로컬 Ollama 연결 시험 결과로 초기 구축의 `setup.ollama_tested`는 성공일 때만 켠다(여러 모델 시험 중 실패한 모델이 지우지 않게).

## 체크리스트

- [x] 게이트웨이 `fit`·길이 초과 판별과 시험(사전 축소, 오류 숫자 비율 축소, 로컬 Ollama 불변)
- [x] 네 단계 호출부에 `fit` 연결과 시험
- [x] 모델 탐색·저장 시 모델 목록 등록·연결 삭제 API와 시험
- [x] 단계 토큰 값 API·검증 시험
- [x] 화면: 연결 시험(탐색→모델별 시험→성공 모델 저장), 연결 삭제, 단계 연결→모델, 토큰 칸, 브라우저 시험
- [x] ARCHITECTURE·개요서·CHANGELOG, README 템플릿, 전체 검증

## 결과

2026-11-12 구현(워커 없이 직접).

- `core/llm/gateway.py`: `invoke(fit=)`, `input_limit`, `context_overflow`, `default_model_lister`, `LlmGateway.list_models`(Codex는 미지원으로 판정). 길이 초과가 HTTP 500으로 와도 `fit`이 있으면 서버 장애로 보지 않고 줄여 다시 보낸다.
- 호출부: `features/interpretation/service.py`(첨부 설명·이미지 요약·메일 해석), `features/triage/service.py`, `domain/rules.py`의 `description_prompt`·`llm_prompt`에 글자 상한 인자.
- API: `POST /api/llm/endpoints/discover`, `POST /api/llm/endpoints/{name}/discover`, `DELETE /api/llm/endpoints/{name}`, 연결 저장 `models`, 단계 `max_tokens`·`num_ctx`.
- 화면: 연결 카드(연결 시험 → 모델별 결과 → 연결 저장/성공 모델 저장, 시험 중지, 모델 직접 시험, 삭제), 단계 카드(단계 연결 → 단계 모델, 출력 최대 토큰·문맥 길이).
- 로컬 Ollama 실제 모델 목록 조회 수동 확인: 9개 모델 이름을 받았다.

| 수용 기준 | 시험 | 결과 |
|---|---|---|
| 문맥 8192 사내 연결로 12,000자 입력이 실패하지 않음, 거부되면 줄여 재시도 | `tests/core/test_llm_context.py`(오류 문구 3형식 판독, 사전 축소, 글자당 3토큰 모델의 거부 뒤 재시도, 로컬 Ollama 불변, fit 없는 호출 불변) | 통과 |
| 연결 시험 모델 목록·모델별 시험·성공 모델만 저장 | `tests/test_llm_settings.py::test_discover_lists_models_and_save_keeps_only_successful_models`, `test_discover_failure_reports_reason_without_key`, 브라우저 `test_llm_settings_browser.py` | 통과 |
| 연결 삭제(모델·키 삭제, 사용 중·ollama 거부) | `test_endpoint_delete_removes_models_and_key_but_protects_used`, 브라우저 | 통과 |
| 단계 연결→모델, 토큰 값 저장·검증 | `test_stage_token_values_are_saved_and_validated`, 브라우저 | 통과 |

검증: `uv run pytest` 전체 통과, ruff·format·mypy·lint-imports 통과, `npm run lint`·`typecheck`·`build` 통과, `MAILMGR_TEST_BROWSER=1` 검색·LLM 설정 브라우저 시험 통과.
