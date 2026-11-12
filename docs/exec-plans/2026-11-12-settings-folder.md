---
type: Execution Plan
title: 설정 폴더 분리와 프롬프트 Markdown 파일
description: LLM 연결·단계·프롬프트, 앱·화면 설정, 등재 규칙을 mail.db에서 설정 폴더(YAML·Markdown)로 옮기고 기존 설정을 한 번 내보낸다
status: planned
---

# 설정 폴더 분리와 프롬프트 Markdown 파일

2026-11-12 사용자 요청. 결정은 [ADR-0010](../design-docs/adr/0010-settings-folder-and-prompt-files.md), 요구사항은 [LLM 연결과 단계별 설정](../product-specs/llm-settings-spec.md)의 "설정 저장"과 수용 기준(2026-11-12 추가분)이다.

## 배경(조사 결과)

- 설정이 든 mail.db 표: `llm_endpoint`, `llm_model`, `llm_stage`, `llm_stage_history`(`core/llm/config.py`), `user_rule`(옛 `sender_rule`은 마이그레이션 원본, `features/triage/user_rules.py`), `setting`의 키 `viewer.block_external_images`·`mailbox.show_interpretation_pending`·`attachments.office`·`attachments.office_enabled`·`interpretation.window`.
- `setting`에 있지만 설정이 아닌 실행 상태(그대로 mail.db): `embedding.model`·`embedding.dim`, `setup.*`, `schedule.hourly_skipped`, `sync.fallback_pst`, `sync.last_notice_build`, GPU 측정값(`app/gpu.py`의 측정 접두어), 마이그레이션 표식(`llm.prompt_db_v1`, `llm.query_rewrite_execution_v1`).
- 단계 설정은 호출마다 `load_stage(conn, stage)`로 읽는다(`core/llm/gateway.py`, `app/assembly.py`, `app/search_runtime.py`, `app/llm_api.py`, `features/search/evaluation.py`). 프롬프트 버전은 `ai_run.prompt_version`에 기록만 하고 다시 처리할지 판단에는 쓰지 않는다(조사: features에서 비교하는 곳 없음). 그래서 버전 형식을 해시로 바꿔도 재처리가 일어나지 않는다.
- 기본 프롬프트는 코드 상수다: `features/triage/domain/rules.py`(`DEFAULT_SYSTEM_PROMPT`), `features/interpretation/domain/rules.py`(`VISION_PROMPT`, `DESCRIPTION_SYSTEM_PROMPT`, `MAIL_SYSTEM_PROMPT`, `MAIL_RETRY_INSTRUCTION`), `features/search/domain/query.py`(`REWRITE_SYSTEM_PROMPT`), `features/search/evaluation.py`(`EVAL_SYSTEM_PROMPT`), `app/llm_defaults.py`(`IMAGE_SUMMARY_PROMPT`와 단계 기본값 조립).
- 등재 판정 결과는 규칙을 `user_rule:{id}`로 가리킨다(`triage_result`). 규칙 ID는 파일로 옮겨도 그대로 유지하고 다시 쓰지 않아야 한다. 판단함 답변이 보낸 사람 규칙을 만든다(`save_sender_rule`).
- 적재 중 409(`app/build/api.py`의 `require_idle`)가 걸리는 설정: Office 설정(`/settings/office`), 해석 시간대(`/settings/interpretation-window`). 둘 다 다음 실행부터 적용해도 되는 값이다. 임베딩 모델·원천 등록·색인 다시 만들기·빌드 시작은 실행 일관성 때문에 그대로 막는다.

## 결정

1. **설정 폴더와 위치** (`app/config.py`)
   - `Settings.config_dir`: 기본 `%APPDATA%\MailManager\config`(없으면 `Path.home()/AppData/Roaming/...`), 환경 변수 `MAILMGR_CONFIG_DIR`, CLI `--config-dir`(`serve`·`run`·`llm`·`notify`·`debug`·`repair` 공통).
   - 시험은 반드시 임시 설정 폴더를 쓴다. 공용 시험 준비(conftest)에서 `MAILMGR_CONFIG_DIR`을 `tmp_path`로 고정해 실제 사용자 설정을 건드리지 않게 한다.
2. **공용 설정 저장소** (`core/config/`, 새 패키지)
   - `ConfigStore(config_dir)`: YAML·Markdown 파일 읽기/쓰기의 단일 경계. 파일마다 수정 시각·크기로 캐시하고 바뀌면 다시 읽는다.
   - 쓰기: 설정 폴더의 `config.lock`(프로세스 간 잠금, 이미 쓰는 `RunLock`과 같은 방식 또는 `msvcrt.locking`) → 임시 파일 → `os.replace`. 잠금은 짧게(파일 하나 쓰는 동안만) 잡는다.
   - YAML은 ruamel.yaml 왕복 모드로 다뤄 사용자 주석·순서를 보존한다(`uv add ruamel.yaml`, lock 갱신).
   - 형식 검사는 pydantic 모델. 실패하면 `ConfigError(file, line, message)`를 기록하고 마지막 정상 값(없으면 기본값)을 돌려준다. 깨진 파일에 대한 저장 요청은 `ConfigBrokenError`로 거부한다.
   - `errors()`: 현재 깨진 파일 목록. 헬스 API와 설정 화면이 읽는다.
3. **settings.yaml 형식** (첫 줄 `version: 1`)
   ```yaml
   version: 1
   viewer: {block_external_images: false}
   mailbox: {show_interpretation_pending: false}
   attachments: {...}   # 지금 setting의 attachments.office·attachments.office_enabled 값과 의미를 그대로 옮긴다
   interpretation: {window: {start: "02:00", end: "07:00"}}
   llm:
     endpoints:            # ollama는 코드 기본값으로 항상 있음(목록에 없어도 됨, 지울 수 없음)
       - {name: company, kind: openai, base_url: ..., data_class: company_mail}
     models:
       - {endpoint: ollama, model: gemma4:e4b}
     stages:
       triage: {endpoint: ollama, model: gemma4:e4b, effort: null, max_tokens: 256, num_ctx: 8192,
                timeout: 600, retries: 2, thinking: false, response_format: json}
   ```
   - 단계 항목이 없으면 그 단계의 코드 기본값을 쓴다. 새 단계(P2 에이전트 등)는 기본값과 프롬프트 파일만 더하면 되고 마이그레이션이 없다.
   - 정확한 칸 이름은 지금 `Endpoint`·`StageConfig`·`ModelEntry` 필드를 따른다(`system_prompt`·`retry_prompt`·`prompt_version`은 YAML에 없다).
4. **프롬프트 파일**
   - 기본값: 저장소 `src/mailmgr/prompts/<단계>.md`, `<단계>.retry.md`(패키지 자료로 포함, `importlib.resources`로 읽음). 위 코드 상수를 모두 이 파일로 옮기고 상수는 지운다. 기능 모듈은 프롬프트를 직접 import하지 않고 단계 설정에서 받는다.
   - 사용자 값: `<설정 폴더>/prompts/<단계>.md`. 파일 내용 전체가 프롬프트다(머리 없음, 끝 공백 줄만 정리).
   - `prompt_version` = SHA-256(시스템 프롬프트 + "\0" + 재시도 프롬프트) 앞 12자. 게이트웨이가 `ai_run`을 기록할 때 이 버전의 내용이 `.history/<단계>/`에 없으면 `<UTC 시각>-<버전>.md`로 저장한다(재시도 프롬프트가 있으면 같은 파일 아래 `---retry---` 구분선 뒤).
   - "기본값 되돌리기" = 사용자 파일 삭제(삭제 전 내용은 이미 `.history`에 있음). 변경 이력 API는 `.history` 파일 목록(시각·버전·기본값 여부)과 내용을 돌려준다.
   - 화면 저장도 같은 파일을 쓴다. 화면에 파일 경로를 보이고 "편집기에서 직접 고쳐도 다음 호출부터 쓰입니다"를 알린다.
5. **rules.yaml 형식**
   ```yaml
   version: 1
   next_id: 7
   rules:              # 목록 순서가 적용 순서
     - {id: 3, name: ..., enabled: true, state: indexed, conditions: [...], exceptions: [...],
        created_at: ..., updated_at: ...}
   ```
   - 조건·예외 구조는 지금 `UserRule`·`Condition` 직렬화와 같다. ID는 `next_id`로만 새로 매기고 다시 쓰지 않는다.
   - `load_rules`·`save_rule`·`reorder_rules`·`save_sender_rule`·`rule_name`과 규칙 삭제 API를 `ConfigStore` 기반으로 바꾼다. 기존 메일 적용(규칙 재적용)은 지금 경로를 그대로 쓴다.
6. **mail.db에서 한 번 내보내기** (서버·정기 실행 시작 시, 설정 폴더 잠금 안에서)
   - `settings.yaml`이 없고 mail.db에 설정 표가 있으면: 연결·모델 목록·단계 실행값·앱 설정 키 → `settings.yaml`, `user_rule` → `rules.yaml`(ID·순서·시각 유지, `next_id`=최대+1), 기본값과 다른 단계 프롬프트 → `prompts/<단계>.md`, `llm_stage_history`의 모든 프롬프트 판 → `.history`(기록 시각 사용).
   - 내보낸 뒤 mail.db `setting`에 `config.exported_v1=<설정 폴더 경로>`를 남긴다. `settings.yaml`이 이미 있으면 내보내지 않는다(설정 폴더가 우선, 여러 데이터 폴더가 한 설정 폴더를 공유 가능).
   - 옛 표는 이번 판에서 지우지 않고 더 이상 읽거나 쓰지 않는다(되돌리기 대비). 삭제는 다음 판의 마이그레이션에서 한다.
7. **호출부 교체**
   - `load_stage`·`load_endpoint`·`save_stage`·`save_endpoint`·모델 목록 함수의 `conn` 인자를 설정 저장소로 바꾼다. 게이트웨이·조립 계층·검색 런타임·LLM API·평가·초기 구축 마법사(연결 화면 공유)·`mailmgr llm` CLI.
   - 화면·앱 설정(`app/viewer_settings.py`, `app/mailbox.py`의 설정, `attachments.office*`, `app/interpretation.py`)을 설정 저장소로 바꾼다.
   - `ensure_default_llm`의 기본값 쓰기와 프롬프트 이전 마이그레이션 코드는 없앤다(기본값은 코드·패키지 파일).
   - Office 설정·해석 시간대 저장의 `require_idle`을 없앤다. 진행 중인 작업은 시작할 때 읽은 값을 쓰고 다음 실행부터 바뀐 값을 쓴다.
   - 헥사고날 규칙: `core/config`는 기능 모듈을 모른다. 등재 규칙 저장은 triage가 소유하는 `rules.yaml` 어댑터로 두고 `ConfigStore`의 파일 읽기/쓰기만 쓴다. lint-imports 계약을 지킨다.
8. **화면**
   - LLM 단계 탭: 단계마다 프롬프트 파일 경로와 현재 버전(해시), 기본값 여부를 보인다. 이력 목록은 `.history` 기준.
   - 상단 상태 배지: 설정 파일 오류가 있으면 "설정 파일 오류"(서버 오류보다 낮고 적재 상태보다 높은 우선순위), 누르면 설정 화면의 오류 목록(파일·줄·이유)으로 간다.
9. **P2·P3 대비(이번에 구현하지 않음, 형식만 정함)**
   - P2 에이전트 단계(도구 고르기, 답변 생성, 근거 확인 등)는 `llm_defaults`에 단계 기본값과 `src/mailmgr/prompts/<단계>.md`를 더하는 것으로 끝난다.
   - P3 페르소나: `<설정 폴더>/personas/<이름>.md`, 머리 `apply_when`(외부 수신자·언어·인물·토픽 조건)과 본문 문체 지시. 페르소나 화면은 P3에서 만든다.

## 체크리스트

- [ ] `core/config`: 저장소·캐시·잠금·원자적 쓰기·pydantic 검사·오류 상태와 단위 시험(동시 쓰기 두 프로세스, 깨진 YAML 줄 번호, 편집기 수정 반영, 주석 보존)
- [ ] `Settings.config_dir`·환경 변수·CLI 인자와 시험 공용 준비의 임시 설정 폴더
- [ ] 기본 프롬프트 Markdown 이전(내용 동일성 시험: 옮기기 전 상수와 바이트 단위 비교), 상수 제거
- [ ] LLM 연결·모델 목록·단계·프롬프트 버전(해시)·`.history`·기본값 되돌리기를 설정 저장소로 교체, `ai_run` 기록 시험
- [ ] 앱·화면 설정 키 교체, Office 설정·해석 시간대의 적재 중 저장 허용 시험
- [ ] 등재 규칙 `rules.yaml` 교체(ID 안정성, 판단함 보낸 사람 규칙, 순서 바꾸기, 삭제, 기존 메일 적용) 시험
- [ ] mail.db 한 번 내보내기 시험(기본값과 같은 프롬프트는 파일을 만들지 않음, 이력 보존, 이미 있으면 건너뜀, 내보낸 뒤 결과 동일: 같은 메일의 등재 판정·단계 설정이 이전과 같음)
- [ ] 적재 쓰기 트랜잭션을 잡은 상태에서 설정 저장이 즉시 성공하는 시험(잠금 분리 증거)
- [ ] 화면: 프롬프트 파일 경로·버전, 이력, 설정 파일 오류 배지·목록, 브라우저 시험
- [ ] 문서 동기화: [데이터 모델 설계](../design-docs/data-model-design.md) 데이터 폴더·표 소유, [LLM 설정 명세](../product-specs/llm-settings-spec.md) 구현 결과, ARCHITECTURE, 개요서, CHANGELOG, SECURITY, AGENTS.md 환경/실행(설정 폴더 인자), 회사 PC 전달 README
- [ ] 전체 검증(pytest, ruff check·format, mypy, lint-imports, web lint·typecheck·build), `graphify update .`

## 수용 기준

[LLM 연결과 단계별 설정](../product-specs/llm-settings-spec.md)의 2026-11-12 "설정 저장" 수용 기준과 같다.
