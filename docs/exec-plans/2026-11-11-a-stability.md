---
type: Execution Plan
title: 묶음 A 서버 안정성과 검색 응답 속도
description: 서버 멈춤 진단·완화, 사용 중 적재 일시중지, 검색 첫 결과 단축, Office 자동 재시도
status: completed
---

# 묶음 A 서버 안정성과 검색 응답 속도

2026-11-11 회사 PC 사용 피드백 14건 중 안정성 묶음이다. 순서는 A → C([메일 표시](2026-11-11-c-mail-display.md)) → B([화면](2026-11-11-b-screens.md)) → D([LLM 설정](2026-11-11-d-llm-settings.md)). 요구사항은 [검색](../product-specs/search-spec.md), [초기 구축](../product-specs/initial-build-spec.md), [첨부](../product-specs/attachment-spec.md) 명세가 원본이다.

## 배경(조사 결과)

- 증상: 서버 프로세스는 살아 있으나 화면이 응답하지 않음(멈춤). 그때 콘솔 로그는 적재 중이었다. 검색뿐 아니라 메일함 목록도 뜨지 않는다.
- 적재(`app/build/worker.py` BuildWorker)는 uvicorn과 같은 프로세스의 스레드다. 뷰어 엔드포인트는 `async`인데 MSG/RTF 파싱을 이벤트 루프에서 동기로 한다. 서버 로그는 stdout뿐이라 남은 기록이 없다.
- 일시정지는 200통 묶음이 끝나야 멈춘다. 검색은 적재를 멈추지 않고 GPU가 바쁘면 리랭커만 건너뛴다.
- 회사 PC 검색: 서버 시작 후 첫 검색 약 1분, 이후 매번 10~20초, "질의 변환 생략: 시간초과"가 매번 표시된다. 질의 변환은 최대 8초를 기다린 뒤 생략된다. 질의 임베딩 모델은 첫 사용 때 CPU로 불러온다.
- Office 보안 문서: 실패가 꽤 있으나 다시 시도하면 성공한다. 자동 재시도가 없고 PowerPoint는 공유 인스턴스(GetActiveObject)를 쓴다.

## 결정

- 프로세스 분리는 하지 않는다. 1단계(아래) 뒤 서버 로그로 원인을 확인하고, 그래도 멈추면 적재 프로세스 분리를 별도 계획으로 판단한다. 분리 비용: 모델 이중 적재(VRAM), 두 프로세스의 SQLite 쓰기 경합, 프로세스 간 GPU 잠금·일시정지 신호, Windows 고아 프로세스 정리.
- "사용 중"은 검색·메일함 목록·메일 열기(뷰어·이미지·첨부) 요청만 센다. 헬스·진행률 조회 같은 자동 폴링은 세지 않는다.
- 사용 중이면 실행 중인 빌드(초기 구축 포함)를 몇 초 안에 멈추고, 마지막 사용 후 10분 동안 사용이 없으면 자동 재개한다. 사용자는 "지금 재개"로 바로 재개할 수 있다. 사용자가 직접 누른 일시정지와는 구분한다(자동 재개하지 않음).
- 검색은 질의 변환을 기다리지 않는다. 원 질문으로 키워드+의미 검색 결과를 먼저 보이고, 변환은 뒤에서 돌려 끝나면 결과를 보강한다.
- 서버 시작 때 질의 임베딩 모델과 질의 변환 모델을 예열하고 Ollama keep-alive로 유지한다.
- Office 처리는 실패 시 잠깐 기다렸다가 최대 2회 자동 재시도하고, 실패 원인을 시간 초과·보호됨·기타로 나눠 기록한다. protected(암호)는 재시도하지 않는다.

## 체크리스트

### 구현 결정

- 첫 검색은 `POST /api/search`에서 원 질문의 키워드·의미 결과를 반환한다. 화면은 이어서 `POST /api/search/enrich`를 요청해 변환 결과·필터 칩을 합친다. 후속 요청에는 별도 저장 토큰이 없어 검색어를 서버 메모리에 보관하지 않는다. 새 검색·필터 변경은 이전 후속 응답을 무시한다.
- 앱의 적재 처리기는 한 항목 크기로 구성해 데이터와 체크포인트를 함께 커밋한다. 물결의 메일 선택 크기는 유지한다. 모델 호출 한 건 자체가 오래 걸리면 그 호출이 끝난 뒤 멈추며, 실제 회사 PC 지연은 별도로 측정한다.
- 자동 일시중지 사유는 `user_active`, 수동 일시정지는 `user`로 구분한다. 마지막 활동 시각은 단조 시계로 측정하고 서버 재시작 뒤 자동 중지 빌드는 다시 대기열로 돌린다. 기존 재개 API와 `POST /api/builds/resume-now`가 즉시 재개를 제공한다.
- 예열은 서버 응답을 막지 않는 백그라운드 스레드에서 캐시된 임베딩과 로컬 Ollama만 준비한다. 외부 endpoint·codex exec는 시작 시 호출하지 않는다. `/api/health`의 `search_warmup`에 구성별 상태를 노출한다.
- 서버 파일 로그는 예외 메시지·소스 줄·요청 값 대신 고정 이벤트, 경로 템플릿, 예외 종류와 스택 위치만 기록한다.
- 질의 임베딩은 GPU 모델이 이미 떠 있어도 CPU 사본을 명시적으로 예열하고 형태소 분석기도 준비한다. 적재 추론 잠금 때문에 첫 결과가 기다리는 경우를 막기 위해서다.
- Office·색인의 선택적 `prepare_batch`는 별도 읽기 전용 스냅샷에서 파일 열기·모델 계산을 한다. 쓰기 단계는 준비 결과와 진행 위치를 함께 저장한다. 자동 필터가 생기면 화면은 필터 범위에 맞춰 결과를 교체하며, 같은 범위의 보강은 메일·스레드별로 합친다.

- [x] 명세 반영 확인: 검색(먼저 결과·보강·예열), 초기 구축(사용 중 일시중지, 한 통 단위 멈춤), 첨부(Office 자동 재시도)
- [x] 서버 로그 파일: `<data>/logs/server.log` 일 단위 회전·14일 보관. uvicorn·앱·빌드 스레드 예외와 요청 지연(1초 초과) 기록. 메일 원문·API 키는 남기지 않는다.
- [x] 이벤트 루프 차단 제거: 뷰어·메일함·검색 API의 동기 파싱·DB 조회를 스레드풀로 옮기거나 동기 엔드포인트로 바꾼다. 적재 중 뷰어 응답 회귀 시험.
- [x] DB 잠금 단축: 적재 단계의 쓰기 트랜잭션을 짧게 나누고 읽기 연결이 쓰기에 막히지 않음을 시험(WAL, busy_timeout 확인).
- [x] 사용 중 일시중지: 활동 기록 미들웨어, 빌드 단계의 한 통(한 항목) 단위 멈춤 지점, 10분 유휴 자동 재개, "지금 재개" API, 사용자 일시정지와 구분. 일시중지 응답 시간 시험(가짜 느린 단계로 수 초 이내).
- [x] GPU 양보: 자동 일시중지 중에는 빌드가 GPU 임대를 놓아 질의 변환·리랭커가 기다리지 않는다.
- [x] 검색 먼저 결과: 원 질문 검색 결과를 즉시 반환하고, 질의 변환은 별도 요청(또는 후속 응답)으로 보강 결과와 필터 칩을 준다. 화면은 "보강된 결과 n건 추가"로 합친다.
- [x] 예열·keep-alive: 서버 시작 시 임베딩·질의 변환 모델 예열, 상태를 헬스 API에 노출("검색 준비 중").
- [x] Office 자동 재시도: 최대 2회·대기 후 재시도, 실패 원인 분류 기록, 가짜 어댑터로 "1회 실패 후 성공" 시험.
- [x] 회사 PC 측정 항목을 [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에 추가: 첫 검색·이후 검색 시간(단계별 timings), 적재 중 메일함 응답, Office 실패율 전후.
- [x] ARCHITECTURE·개요서·CHANGELOG 동기화, 전체 검증(pytest·ruff·lint-imports·mypy·web lint/typecheck/build·graphify)

## 수용 기준

- 적재가 도는 동안 메일함 첫 화면과 메일 열기가 3초 안에 뜬다(샘플 사본, 개발 PC).
- 검색·메일함 요청 후 5초 안에 빌드가 "사용 중 일시중지" 상태가 되고, 10분 무사용 후 자동 재개된다. 사용자 일시정지는 자동 재개되지 않는다.
- 질의 변환이 시간초과여도 첫 결과가 변환을 기다리지 않는다(개발 PC 예열 후 2초 이내).
- 서버를 강제 종료하기 전의 예외·느린 요청이 `server.log`에 남는다.
- 1회 일시 실패하는 가짜 Office 문서가 자동 재시도로 완료된다. 암호 문서는 재시도 없이 protected다.

## 미정·후속

- 1단계 뒤에도 멈추면 적재 프로세스 분리 계획을 따로 세운다.


## 결과

완료(2026-11-12 검증). 커밋과 의존성 변경은 없고 127.0.0.1:8765의 사용자 서버를 종료하거나 재시작하지 않았다. 시험 서버는 임의의 다른 포트 또는 네트워크를 쓰지 않는 TestClient를 사용했다. 검증 산출물은 `.pytest_cache/stability-validation/`에 있다.

| 검증 | 결과 |
|---|---|
| `uv run pytest` | 종료 0, 669 passed·33 skipped (235.09초), `pytest.txt` |
| `uv run ruff check .` | 종료 0, All checks passed |
| `uv run ruff format --check .` | 종료 0, 227 files already formatted |
| `uv run lint-imports` | 종료 0, 3 kept·0 broken |
| `uv run mypy` | 종료 0, 132 source files에서 오류 없음 |
| `cd web && npm run lint` | 종료 0 |
| `cd web && npm run typecheck` | 종료 0 |
| `cd web && npm run build` | 종료 0, 25 modules transformed |
| 수용 기준 집중 시험 | 종료 0, 29 passed (9.37초), `acceptance.xml` |
| `MAILMGR_TEST_BROWSER=1` 검색·메일함·뷰어 시험 | 종료 0, 8 passed (29.49초), `browser.txt` |
| `graphify update .` | 종료 0, 3711 nodes·10844 edges·197 communities; 정적 추출만 수행 |
| 문서·개요서·diff | OKF·상대 링크·인덱스 존재, `git diff --check`, 시크릿 패턴 검사 통과; 개요서 파일 열기·클릭·Enter·390px 반응형 통과, 외부 요청 0·페이지 오류 0 |

### 수용 기준별 증거

| 기준 | 시험과 결과 |
|---|---|
| 1. 적재 중 메일함·메일 열기 3초 | `tests/features/viewer/test_viewer.py::test_sample_copy_mailbox_and_viewer_under_active_build`: 샘플 PST 사본 2통의 실제 파싱과 쓰기 중 API 조회, 메일함 0.031초·뷰어 0.016초. `test_mailbox_and_viewer_remain_responsive_during_build`, `test_slow_viewer_parsing_does_not_block_health`, `test_reader_is_not_blocked_by_uncommitted_writer`도 통과 |
| 2. 5초 내 자동 중지·10분 재개·수동 중지 유지 | `tests/test_stability.py::test_activity_pause_resume_and_manual_pause`: 느린 가짜 항목 후 5초 이내 중지, 단조 시계의 599초에는 유지·601초에는 재개, 수동 중지는 유지. `test_activity_paths_exclude_polling`, `test_application_handlers_use_one_item_transactions`, `test_activity_pause_returns_build_gpu_lease` 통과; 개별/전체 지금 재개 API와 GPU 반환 확인 |
| 3. 변환을 기다리지 않는 2초 내 첫 결과 | `tests/features/search/test_search_api.py::test_first_results_do_not_wait_for_rewrite`, `test_rewrite_timeout_does_not_remove_first_results`: 가짜 임베딩을 예열한 검색에서 첫 응답 2초 이내, 후속 시간초과에도 최초 메일 유지. `tests/core/test_embedding_query.py`의 적재 추론 중 CPU 사본·GPU가 떠 있을 때 CPU 예열 시험과 `test_search_warmup_is_background_local_and_reports_components` 통과. 브라우저의 `test_first_results_enrichment_and_stale_responses`는 먼저 표시·1건 추가·늦은 이전 응답 배제를 검증 |
| 4. 예외·느린 요청 로그와 강제 종료 전 보존 | `tests/test_stability.py::test_server_log_records_slow_requests_and_safe_exceptions`, `test_build_exception_is_in_server_log`, `test_server_log_is_flushed_before_forced_shutdown`, `test_server_log_retention_is_daily_fourteen_days` 통과. 실제 1.05초 요청·앱/빌드 예외·시험 자식 강제 종료 뒤 파일 확인, 원문·키·실제 경로 값 미포함 |
| 5. Office 일시 실패 복구·protected 무재시도 | `tests/features/attachments/test_office_job.py::test_transient_office_failure_retries_and_protected_does_not`: 첫 실패 뒤 1초 대기·2회째 성공, protected는 1회만. `test_office_timeout_retries_at_most_twice_and_records_category`: 총 3회·대기 1/2초·OfficeTimeout 기록. `test_office_read_and_retry_wait_do_not_hold_writer_lock`, `test_office_cleanup_failure_is_an_item_failure`도 통과 |

### 변경 파일

- 서버·조립: `src/mailmgr/app/observability.py`, `server.py`, `viewer_api.py`, `search_api.py`, `search_runtime.py`, `assembly.py`, `build/worker.py`, `build/api.py`.
- 공용 핵심: `src/mailmgr/core/embedding/model.py`, `jobs/gpu.py`, `jobs/runner.py`, `llm/gateway.py`.
- 기능: `src/mailmgr/features/attachments/office.py`, `attachments/adapters/office_com.py`, `attachments/domain/result.py`, `interpretation/adapters/ollama.py`, `interpretation/recent.py`, `search/service.py`.
- 화면: `web/src/search.tsx`, `web/src/http.ts`, `web/src/build.tsx`.
- 시험: `tests/test_stability.py`, `tests/test_gpu_policy.py`, `tests/core/test_gpu.py`, `tests/core/test_embedding_query.py`, `tests/features/search/test_search_api.py`, `tests/features/search/test_browser.py`, `tests/features/attachments/test_office_job.py`, `tests/features/viewer/test_viewer.py`.
- 문서·개요서: 이 계획, `docs/exec-plans/2026-11-11-company-pc-check.md`, `docs/ARCHITECTURE.md`, `docs/CHANGELOG.md`, `overview/index.html`.
- 요구된 빌드·그래프 검증은 편집 범위 밖의 무시된 생성물 `web/dist/`, `graphify-out/`도 갱신했다. 작업 도중 다른 변경으로 나타난 `docs/exec-plans/2026-11-11-c-mail-display.md`는 수정하지 않았다.

### 검토와 미검증 항목

- 별도 작업자 없이 작성자가 명세·계층 의존성·데이터 원자성·요청 동시성·비밀 로그 배제·화면 응답 순서를 자체 검토했다. 준비 단계는 읽기 전용 연결로 강제하고, 준비 중 실패하면 기존 벡터·모델 고정 설정·체크포인트가 그대로 보존되는 기존 시험도 통과했다.
- 실제 Outlook COM·Office·LLM·임베딩·작업 스케줄러·GPU·5만 통 규모·실제 검색 평가 옵트인은 실행하지 않았다. 실행한 옵트인은 브라우저뿐이며 모델·Office는 가짜 어댑터, 원본 파싱은 샘플 PST 사본을 사용했다. 외부 API와 `codex exec`는 호출하지 않았다.
- 한 항목 자체의 Office 열기(기존 120초 제한)나 LLM 호출이 오래 걸리면 그 항목이 끝난 뒤 중지한다. 실제 회사 PC에서 모든 단계의 5초 중지·실제 모델의 2초 첫 결과·A4000 메모리·처리량을 확인해야 하며 측정 항목을 회사 PC 체크리스트에 추가했다. 적재 프로세스는 분리하지 않았다.
- 일일 회전·14개 보관은 핸들러 설정과 즉시 flush를 검증했으며 실제 14일 경과를 기다린 시험은 아니다. 예열 실패/캐시 미존재는 헬스에 노출하고, 상단 준비·활동 배지는 묶음 B가 맡는다. 검색의 서버 측 단계 경계 취소·중지 버튼·5종 정렬 역시 묶음 B 범위다.
- graphify의 심볼 없는 파일 경고와 커뮤니티 이름 변경 경고가 있었지만 종료 코드는 0이다. LLM 이름 갱신·문서 의미 추출은 실행하지 않았다.
