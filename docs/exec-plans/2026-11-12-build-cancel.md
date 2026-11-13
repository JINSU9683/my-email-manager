---
type: Execution Plan
title: 적재 이번 실행 취소
description: 일시정지·재개와 별도로 빌드 한 번을 끝내는 취소, Outlook 실행 재시도 대기 중 멈춤
status: completed
---

# 적재 이번 실행 취소

2026-11-12 사용자 요청: "적재 하다가 일시정지/재개 말고, 그냥 그 턴을 취소하는것도 만들어주세요."
요구사항은 [초기 구축 명세](../product-specs/initial-build-spec.md), 설계는 [초기 구축 설계](../design-docs/initial-build-design.md)의 "이번 실행 취소"를 따른다.

## 결정(조정자 판단)

- 새 빌드 상태 `cancelled`. `build` 표의 CHECK 제약 때문에 마이그레이션 4와 같은 방식(새 표 복사·FK 보존·인덱스 재생성)으로 앱 마이그레이션 7을 추가한다.
- 저장된 결과는 되돌리지 않는다. 남은 메일은 물결 대상 규칙("파이프라인이 끝나지 않은 메일")으로 다음 정기 빌드가 이어 받는다.
- `rebuild_index`는 취소하지 않는다(색인을 지운 뒤 채우는 중).
- 확인은 브라우저 대화상자가 아니라 화면 안 두 단계 버튼으로 한다.

## 체크리스트

- [x] 마이그레이션 7: `build.state`에 `cancelled` 허용. 기존 행·`build_step` FK 보존.
- [x] 작업 스레드: 취소 요청(메모리), 경계에서 `cancelled` 저장(`finished_at`, `pause_reason` NULL), 끝나지 않은 작업을 실패+`params.cancelled`로 표시, 취소가 일시정지보다 우선. 대기·일시정지·실패 빌드는 즉시 취소.
- [x] API: `POST /api/builds/{id}/cancel`(404·409 규칙), `GET /api/builds/current`에 `cancelling`. 재개·다시 시도는 취소된 빌드에 409.
- [x] 취소된 빌드: 1시간 실행 차단·헬스 배지 오류·최근 오류·실패 목록에서 제외, 실행 기록(`log_run`)에 `cancelled`와 처리 수.
- [x] Outlook 실행 재시도 대기를 멈춤 요청 확인 가능한 짧은 대기로 바꾼다(일시정지·취소·서버 종료).
- [x] 화면: 적재 표에 "이번 실행 취소" → "취소할까요? 처리한 메일은 남고 남은 메일은 다음 정기 실행이 이어 처리합니다" [취소 확정]·[돌아가기], `cancelling` 안내, "취소됨" 상태 표시, 초기 적재 마법사는 usable이 아닌 취소면 다시 시작 가능.
- [x] 시험(가짜 핸들러): 진행 중 취소·일시정지 빌드 취소·실패 빌드 취소, 취소 뒤 재개 409, 다음 정기 빌드가 남은 메일만 처리, 1시간 실행 비차단, Outlook 재시도 대기 중 멈춤, 마이그레이션 보존.
- [x] ARCHITECTURE·overview·CHANGELOG 동기화, 전체 검증, graphify 갱신.

## 구현 메모 (2026-11-13)

- 취소 요청은 일시정지처럼 메모리에 보관하고, 실행 중 HTTP 요청은 쓰기 잠금을 기다리지 않고 반환한다. 완료·일시정지·실패 저장과 취소 요청 검증은 같은 재진입 잠금으로 보호한다. 마지막 단계가 끝난 경우와 서버 종료가 겹친 경우도 취소를 우선 저장한다.
- 미완료 작업을 취소하는 트랜잭션은 `build_step.job_id`뿐 아니라 수집 단계 `result.jobs`의 모든 COM·대체 PST 작업도 포함한다. 완료 작업·결과·진행 위치는 남기고, 실행 로그의 처리 수는 중복을 제거한 전체 하위 작업의 합이다.
- 작업 경계에서 이미 저장한 취소가 실행기의 일시정지 쓰기로 덮이지 않게 했다. 준비 단계 뒤 중단과 일반 묶음 경계 중단 모두 회귀 시험으로 확인했다.
- `launch_with_retries`의 재시도 횟수·간격은 유지하고 `sync_outlook`에서 주입하는 대기를 0.25초 이하로 나눴다. `sleep`·단조 시계를 주입할 수 있고, 가짜 sleep이 실제 시계를 진행시키지 않는 기존 시험도 지원한다. 마지막 Outlook 연결 시도 중 멈춤이 들어오면 대체 PST를 시작하지 않는다.
- `ARCHITECTURE` 빌드 설명을 먼저 갱신하고 개요서 두 카드와 Unreleased 맨 위 한 항목을 동기화했다. 검색 평가에 관한 기존 변경과 다른 사람이 추가한 `scripts/stress_build.py`는 수정하지 않았다. 커밋·stash·reset·checkout은 하지 않았다.

## cancelled 관련 쿼리 검토

| 위치 | 처리와 이유 |
|---|---|
| `app/schema.py`, 마이그레이션 7 | 상태 CHECK에 `cancelled`를 더하고 기존 빌드·단계·작업 FK·결과·인덱스를 보존한다. |
| `build/worker.py`, `enqueue` hourly 차단 | 기존 허용 목록 `queued/running/paused/failed`를 유지한다. `cancelled`는 끝난 실행이므로 막지 않는다(회귀 시험). |
| `build/worker.py`, GPU 대기 재개·자동 활동 재개·실행 대상·동종 정기 요청 합치기 | 기존 활성 상태 허용 목록을 유지해 취소 이력이 자동 재개·실행·합치기 대상이 되지 않는다. |
| `build/worker.py`, `resume`·취소 요청 검증 | 재개는 paused/failed만, 취소는 queued/running/paused/failed와 rebuild_index 제외. 끝난 빌드 요청은 409. |
| `build/worker.py`, `cancel_build`·`_boundary`·`_paused` | 작업과 빌드 취소를 함께 저장하며, 큐의 명령이 경계에서 먼저 취소한 경우 이미 저장된 상태를 보존한다. |
| `build/runs.py`, `BUILD_JOBS`·`processed_count` | 직접 작업과 `result.jobs`를 UNION으로 합쳐 모든 미완료 하위 작업을 취소하고 처리 수를 한 번씩 센다. |
| `build/api.py`, `build_status`·`stage_progress` | 취소 빌드/취소 작업의 실패 수·오류 표시는 제외하되 누적 처리 수는 보존한다. 끝난 취소 빌드의 단계 상태는 대기다. |
| `build/api.py`, `recent_build_errors`·`failures`·`retry_build` | 취소 작업·취소 빌드의 오류를 숨기고 실패 재시도에서 제외한다. 취소 빌드의 재시도는 상태 검사로 409. |
| `build/api.py`, `busy`·`current` | busy의 활성 상태 허용 목록은 그대로 사용한다. current는 취소 이력도 반환하며 활성 빌드 뒤에 놓고 `cancelling`은 미완료 상태에서만 표시한다. |
| `build/api.py`, setup 완료/초기 시작 이력 | `done 또는 usable` 조건을 유지한다. 검색 준비 전 취소는 완료가 아니고 마법사 5단계에서 다시 시작한다. 이미 usable이면 취소 뒤에도 검색 결과와 완료 자격을 유지한다. |
| `app/server.py`, health 활성 빌드 | running/queued/paused/failed 허용 목록을 유지해 취소 이력을 오류/진행 상태로 고르지 않는다. |
| `app/server.py`, 마지막 완료 결과 | done/failed/cancelled를 함께 고르고 failed일 때만 오류를 만든다. 실패 실행을 취소한 뒤 옛 실패 배지가 남는 것을 막는다. |
| `app/assembly.py`, 마지막 야간 완료 | **cancelled를 포함**한다. 새 취소 뒤 이전 야간 실패를 최신 실패로 다시 알리지 않으며, 취소 실행의 failed 단계 결과도 알리지 않고 알림 커서만 전진한다. |
| `core/jobs/runner.py`, `FAILED_ITEMS`·중단 상태 쓰기 | cancelled 매개변수를 가진 작업의 실패를 재시도 대상으로 고르지 않고, 경계에서 저장한 failed+cancelled를 paused로 덮지 않는다. core는 앱의 build 표를 참조하지 않는다. |

## 추가 시험

`tests/test_build_cancel.py`에 13개 함수, 매개변수 조합을 포함해 21개 시험을 추가했다.

- `test_cancel_commits_current_item_and_wins_over_pause_and_shutdown`
- `test_cancel_api_finishes_idle_builds_and_rejects_terminal_or_rebuild`
- `test_running_cancel_api_returns_before_item_finishes`
- `test_cancel_migration_preserves_rows_and_foreign_keys`
- `test_cancelled_jobs_cannot_run_or_supply_retry_items`
- `test_outlook_retry_wait_stops_without_fallback`
- `test_cancel_at_final_boundary_is_saved`
- `test_cancelled_capture_marks_all_child_jobs_and_counts_them`
- `test_next_periodic_wave_only_selects_unfinished_mail_after_cancel`
- `test_cancelled_nightly_does_not_notify_its_own_or_older_sync_failure`
- `test_outlook_stop_on_last_launch_does_not_start_fallback`
- `test_job_stop_does_not_overwrite_cancellation_saved_at_boundary`
- `test_build_stops_during_outlook_retry_wait`

최초 11개 시험의 미구현 실패를 확인한 뒤 구현했다. 마지막 완료 경계, 마지막 Outlook 실패 시 대체 경로, 취소한 야간 실패 알림, 작업 중단 상태 덮어쓰기는 별도 실패를 재현한 뒤 보완했다. 다음 정기 실행의 잔여 처리 시험은 실제 정규화·판정·첨부·Markdown·색인 파이프라인과 가짜 임베딩을 사용한다.

## 화면 검증

임시 설정·DB·가짜 핸들러로 `127.0.0.1:18765`에서 최종 웹 빌드를 열었다. 화면 안 확인과 돌아가기, rebuild_index의 취소 버튼 제외, 일시정지 실행 취소, 검색 준비 전 새 초기 적재 시작, 진행 중 취소 응답·안내·버튼 비활성, 항목 저장 뒤 취소됨과 처리 수 보존, 새로고침 뒤 다시 시작 버튼을 확인했다. 브라우저 확인 대화상자는 열리지 않았으며 브라우저 콘솔 오류도 없었다. 시험 탭과 서버는 종료했다.

## 변경 파일

- 코드: `src/mailmgr/app/schema.py`, `src/mailmgr/app/build/worker.py`, `src/mailmgr/app/build/api.py`, `src/mailmgr/app/build/runs.py`, `src/mailmgr/app/server.py`, `src/mailmgr/app/assembly.py`, `src/mailmgr/features/ingestion/com_job.py`, `src/mailmgr/core/jobs/runner.py`
- 화면: `web/src/build.tsx`, `web/src/health.tsx`
- 시험: `tests/test_build_cancel.py`
- 문서: `docs/ARCHITECTURE.md`의 빌드 부분, `docs/CHANGELOG.md`의 Unreleased 첫 항목, `overview/index.html`, 이 실행 계획

## 검증 결과

최종 코드로 아래 명령을 실행하고 모두 종료 코드 0을 확인했다. `pytest -q`는 프로젝트 기본 `-q`와 합쳐 성공 요약을 생략하므로 마지막 진행률 줄과 프로세스 종료 코드를 기록했다. `git diff --check`, 추가 행 시크릿 패턴 검사(0건), OKF frontmatter·실행 계획의 상대 링크와 인덱스 등록도 통과했다.

| 명령 | 마지막 결과 | 종료 코드 |
|---|---|---|
| `uv run pytest -q` | `...                                                                      [100%]` | 0 |
| `uv run ruff check .` | `All checks passed!` | 0 |
| `uv run ruff format --check .` | `264 files already formatted` | 0 |
| `uv run mypy` | `Success: no issues found in 147 source files` | 0 |
| `uv run lint-imports` | `Contracts: 3 kept, 0 broken.` | 0 |
| `cd web; npm run lint` | `npm notice run oxlint` (오류 출력 없음) | 0 |
| `cd web; npm run typecheck` | `npm notice run tsc -b` (오류 출력 없음) | 0 |
| `cd web; npm run build` | `✓ built in 136ms` | 0 |
| `graphify update .` | `Code graph updated. For doc/paper/image changes run /graphify --update in your AI assistant.` | 0 |

## 남은 위험과 범위

- 실제 Outlook·회사 PST·사내 API·실제 LLM/GPU는 이번 자동 시험에서 호출하지 않았다. COM 호출 자체가 운영체제에서 멈춘 경우에는 해당 호출이 반환한 뒤 경계에서 취소하며, 재시도 대기에는 0.25초 이하 간격으로 반응한다.
- 설계대로 취소 요청은 메모리 상태다. 취소를 저장하기 전에 프로세스를 강제 종료하면 기존 running 빌드 이어하기가 적용된다. 정상 서버 종료와 취소 요청이 겹치는 경우는 취소 저장을 시험했다.
- graphify는 코드 그래프만 로컬에서 갱신하며 문서 의미 추출·커뮤니티 이름의 LLM 갱신은 실행하지 않는다.
