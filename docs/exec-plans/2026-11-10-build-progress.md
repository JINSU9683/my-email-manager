---
type: Execution Plan
title: 정기 빌드와 단계별 진행 표시
description: 1시간 수집 차단, 파이프라인 전체 물결, GPU 대기, 단계·배치 진행 표시 구현과 검증
status: completed
---

# 정기 빌드와 단계별 진행 표시

- [x] 설계와 현재 코드·테스트를 확인하고 1시간 수집 건너뜀을 단일 진입점에 구현한다.
- [x] 작업 실행기에 잔여 수를 추가하고 각 단계의 선택 범위와 완료 상태를 검증한다.
- [x] 종류별 물결 크기, 정기 빌드 물결과 고정 대상 이어하기를 구현한다(hourly 50통, 나머지 200통).
- [x] 정규화 이후가 밀린 메일까지 선정하고 모든 단계의 범위를 고정 번호로 제한하며, 이전 미완료 빌드를 전환한다.
- [x] GPU 검사 포트·측정 어댑터·중단 가능한 대기·자동 재개·필요량 설정을 연결한다.
- [x] 배치 수·기간 API와 화면을 연결하고 현재 구조·개요서·변경 이력을 동기화한다.
- [x] 전체 검사와 변경·시크릿 유출 여부를 검토한다.
- [x] 마지막 코드 기준 graphify 갱신을 확인한다.

## 검증 메모

- 단계별 사건 커서·물결 한도·실패 재시도 원본 범위를 가짜 데이터와 실제 SQLite로 검증한다.
- 파일·메일 개별 해석 작업은 콜백·입력 지문·파일 조립이 필요한 선택을 SQL COUNT로 대체할 수 없다. 매 묶음 전체 입력을 다시 조립하지 않도록 실행 중 잔여 수는 알 수 없음, 완료 시 0을 보고한다. 최근순 합친 해석과 검색 색인은 이미 고른 실행 목록의 길이를 재사용한다.
- 대용량 전체 적재 비교는 `MAILMGR_TEST_SCALE=1`이 필요한 별도 측정이며 일반 검사 결과와 구분한다.

## 구현과 변경 파일

- 조립: `src/mailmgr/app/assembly.py`, `app/gpu.py`(추가), `app/search_runtime.py`, `app/schema.py`, `app/build/{worker,api,env,waves}.py`(`waves.py` 추가). 1시간 건너뜀을 enqueue로 모으고, 미완료 조건 조합·고정 대상 저장·업그레이드·GPU 여유 확인을 연결했다.
- 공용 핵심: `src/mailmgr/core/events/__init__.py`, `core/jobs/{runner,gpu}.py`, `core/store/schema.py`. 잔여 수, 입력 사건 판별 완료 기록, 중단 시 묶음 롤백과 GPU 대기를 구현했다. 사건 판의 완료 기록은 처리 중 생긴 새 사건까지 완료로 인정하지 않는다.
- 기능: `src/mailmgr/features/ingestion/{normalize,okf,schema}.py`, `features/triage/service.py`, `features/attachments/{service,office}.py`, `features/interpretation/{service,recent}.py`, `features/search/service.py`. 단계별 선택·잔여 수·물결 제한과 일반 사건 경로의 중복 생략을 연결했다. 파일 해시 조회 인덱스를 추가했다.
- 화면·문서: `web/src/build.tsx`, `docs/ARCHITECTURE.md`, `overview/index.html`, `docs/CHANGELOG.md`, 이 실행 계획과 `docs/exec-plans/index.md`.
- 시험: `tests/core/{test_jobs,test_gpu,test_store}.py`, `tests/features/ingestion/{test_waves,test_offline_migration}.py`, `tests/{test_schedule_runs,test_interpretation_window_api}.py`, 새 `tests/{test_build_progress,test_gpu_policy,test_pipeline_waves}.py`.
- 작업 시작 전부터 있던 검색 품질·메일 뷰어 명세 등의 변경은 보존했다. 커밋하지 않았다.

## 추가한 시험 이름

- `test_remaining_updates_total_after_batch_and_overrides_total`
- `test_hourly_skips_oldest_unfinished_and_resets`, `test_other_regular_builds_keep_same_kind_deduplication`, `test_hourly_cli_logs_skip_for_paused_build`
- `test_pipeline_remaining_decreases_and_total_matches`, `test_office_remaining_uses_hash_cursor`, `test_recent_remaining_excludes_deferred_mails`
- `test_interpretation_done_has_zero_remaining`, `test_individual_interpretation_reports_unknown_until_done`
- `test_hourly_api_reports_skips_and_logs`, `test_retry_remaining_counts_only_original_job_and_cursor`, `test_normalize_remaining_omits_wave_attempts_and_completed_event_cursor`
- `test_build_kind_selects_wave_size`, `test_all_waves_resume_fixed_ids_after_new_mail`
- `test_memory_shortage_waits_then_acquires_and_search_never_waits`, `test_memory_wait_timeout_and_cancel_interrupt_without_ownership`
- `test_monitor_adds_our_ollama_and_process_memory_and_remembers_override`, `test_gpu_busy_rolls_back_batch_and_regular_request_resumes_fixed_wave`
- `test_gpu_wait_observes_pause_and_exposes_memory_status`, `test_gpu_settings_api_validates_and_persists`, `test_live_gpu_memory_metadata`(옵트인)
- `test_triaged_thousand_first_two_hundred_are_searchable_then_resume_fixed_batch`
- `test_legacy_triage_cursor_skips_existing_decisions_and_exclusion_cleans_artifacts`
- `test_wave_counts_stay_nonnegative_when_capture_follows_cached_count`
- `test_upgrade_preserves_capture_and_state_and_cancels_old_pipeline`

## 성능과 화면 확인

- 판정까지 끝난 합성 1000통에서 첫 최신 200통을 첨부·Markdown·색인까지 처리: 3.107초. 새 메일 유입·고정 배치 재개를 포함한 나머지 적재까지 20.659초. 가짜 임베딩·LLM 없는 판정, 실제 SQLite·파일 출력이며 원본 확보·사전 정규화/판정 시간은 제외했다.
- 위 1001통 저장소에 새 메일 50통을 더한 hourly 물결: 1.188초. 일반 사건 경로로 다시 처리했을 때 추가 임베딩 호출은 0회였다.
- 기존 합성 5만 통 DB를 임시 폴더로 복제해 파이프라인 미완료 COUNT를 3회 측정: 0.2957 / 0.2902 / 0.2901초. 원본 DB는 읽기 전용으로 열었다. API는 빌드 카드마다 반복하지 않고 한 응답에서 이 COUNT를 한 번만 실행한다.
- Headless Chromium에서 1시간 건너뜀, 처리 65/전체 200/남은 135, 배치·기간, GPU 대기·일시정지 사유와 진행 막대를 확인했다. 개요서의 로컬 CSS 로딩·SVG 클릭 설명도 확인했다. 화면 시험의 GPU 수치는 가짜 응답이다.
- 화면 사본: `C:/Users/jinsu/AppData/Local/Temp/mailmgr-build-ui-c6h4q_0d/build-progress.png`.

## 미실행 범위

- 5만 통 전체를 200통 초기 물결과 50통 hourly 물결로 끝까지 처리하는 비교는 실행하지 않았다. 5만 통은 위 COUNT만 실측했다.
- 실제 GPU 모델 적재·메모리 경쟁, 실제 Outlook·Office COM·작업 스케줄러·LLM·임베딩의 옵트인 시험은 실행하지 않았다. GPU 실측 시험은 `MAILMGR_TEST_GPU=1`일 때만 실행한다.
- 처음 전체 시험 중 샘플 PST가 Outlook에 잠겨 일부 fixture가 실패했다. 조정자가 사용자의 Outlook 종료를 확인한 뒤 전체 시험을 다시 실행했다.

## 최종 명령 결과

아래 검사는 최종 코드로 실행했다(마지막 전체 시험 2026-11-11). 모두 종료 코드 0이다.

| 명령 | 출력 끝부분 |
|---|---|
| `uv run pytest` | `640 passed, 28 skipped in 239.80s (0:03:59)` |
| `uv run ruff check .` | `All checks passed!` |
| `uv run ruff format --check .` | `215 files already formatted` |
| `uv run lint-imports` | `Analyzed 205 files, 826 dependencies.` / `Contracts: 3 kept, 0 broken.` |
| `uv run mypy` | `Success: no issues found in 125 source files` |
| `cd web; npm run lint` | `oxlint` 실행 완료 |
| `cd web; npm run typecheck` | `tsc -b` 실행 완료 |
| `cd web; npm run build` | `23 modules transformed` / `built in 98ms` |
| `graphify update .` | `Rebuilt: 3451 nodes, 10081 edges, 197 communities` / `Code graph updated.` |
| `git diff --check` | 오류 없음(줄바꿈 LF/CRLF 변환 안내만 출력) |

OKF frontmatter, 문서 인덱스 링크, 개요서 로컬 리소스를 확인했다. 변경된 추가 내용과 새 파일의 토큰 패턴 검사에서 시크릿 후보는 0건이었다. 커밋과 실제 운영 데이터 변경은 하지 않았다.

`graphify-out/`의 코드 그래프와 HTML·보고서가 갱신되었다. 지원하지 않는 확장자·심볼 없는 파일·커뮤니티 이름 안내가 있었으며 문서 의미 추출이나 LLM 라벨링은 추가 실행하지 않았다.
