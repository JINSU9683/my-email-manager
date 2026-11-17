---
type: Execution Plan
title: 최신순 물결 적재 구현과 검증
description: 작업 B의 구현 범위, 샘플 사본 비교, 첫 검색 준비 시간과 전체 검증 결과
status: completed
---

# 최신순 물결 적재 구현과 검증

[요구사항](../product-specs/initial-build-spec.md)과 [빌드 설계](../design-docs/initial-build-design.md)를 먼저 갱신하고 구현했다. 원본 변경 사건 처리는 [수집 설계](../design-docs/ingestion-design.md#정규화-작업)에 기록했다.

## 수행 항목

- [x] 원본 확보 뒤 첫 200통·이후 1000통의 최신순 물결, initial·pst_add에 적용
- [x] 첫 색인 뒤 영속 usable 상태, 단계 결과, 설정 완료 API·마법사 다음 버튼 허용
- [x] 물결 번호·단계별 누적 처리 수·실제 검색 가능 수·미완료 물결 대상 수 표시
- [x] 모든 물결 뒤 해석 시간대 규칙과 후속 Markdown·색인 유지
- [x] 수집 사건·정규화 시도 번호 마이그레이션, 중복 방지와 변경 원본 재정규화
- [x] 물결 안 서버 종료·재시작, 물결 사이 일시정지·재개, 실패 격리·재시도 시험
- [x] 작은 물결(3·5통), 날짜 누락·동일 시각의 id 역순, PST 추가 시험
- [x] 늦은 사람 회신의 이전 물결 승격·색인 갱신, 자동 회신의 잘못된 승격 방지
- [x] 샘플 사본의 직렬·물결 최종 결과 비교와 가짜 임베딩·실제 KURE 측정
- [x] 브라우저에서 사용 가능 문구·다음 버튼 활성화·6단계 이동 확인
- [x] 전체 pytest와 최종 정적 검사 결과 확정

## 측정과 동일성

2026-11-10, 개발 PC의 샘플 PST 296통을 임시 폴더로 복사한 사본만 열었다. 같은 시험 프로세스에서 직렬 경로와 물결 경로를 연달아 실행했다. 분류기는 `None`, 해석은 가짜 완료 핸들러로 제외했다. 시간은 원본 확보부터 재며, KURE는 캐시·오프라인 모드만 사용하고 두 경로 모두 라이브러리·CUDA 초기화 후 모델을 내린 상태에서 시작했다. 키워드 토큰화는 두 경로 모두 항등 함수이므로 실서비스 전체 속도로 일반화하지 않는다.

| 임베딩 | 직렬 전체(첫 검색) | 물결 첫 200통 검색 준비 | 물결 전체 |
|---|---:|---:|---:|
| 가짜 해시 임베딩 | 13.050초 | 10.457초 | 14.133초 |
| 실제 KURE-v3, RTX 3070 Ti | 25.634초 | 19.429초 | 28.725초 |

실제 KURE에서 첫 검색 준비는 직렬 전체 대기보다 약 24% 짧고, 전체 시간은 약 12% 늘었다. 물결마다 목록 마무리·검색 변경 확인·모델 재적재가 있어 전체 처리량 향상을 보장하지 않는다. GPU를 다른 작업자와 공유하므로 수치는 참고값이며 1만 통 환경의 시간은 별도 확인해야 한다.

`tests/features/ingestion/test_waves.py`는 첫 200통의 본문 대상이 날짜·id 내림차순 집합과 같은지 확인한다. 합성 3통 물결은 실제 색인 대상도 최신 3통인 것을 확인한다. 최종 비교는 mail_body(서명·규칙 판 포함), body_block(종류·순서·본문·인용 연결·머리), thread_member(스레드 구성·부모·근거·깊이), 현재 등재 상태, 색인 소유 대상·상태를 대조한다. 생성 순서에 따라 달라지는 블록·스레드 내부 번호는 메일 식별자·스레드 구성으로 치환해 비교한다. 가짜 임베딩과 실제 KURE 모두 동일성을 통과했다.

## 재현 명령과 검증

- `uv run pytest`: 472개 통과·21개 건너뜀, 192.94초
- `uv run ruff check .`: 통과
- `uv run ruff format --check .`: 193개 파일 통과
- `uv run lint-imports`: 계약 3개 유지·위반 0개
- `uv run mypy`: 소스 116개 통과
- `cd web`에서 `npm run lint`, `npm run typecheck`, `npm run build`: 모두 통과
- `MAILMGR_TEST_BROWSER=1`에서 `uv run pytest tests/features/search/test_browser.py::test_setup_next_is_enabled_after_first_searchable_wave -q`: 1개 통과
- `MAILMGR_TEST_EMBED=1`, `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `TRANSFORMERS_OFFLINE=1`에서 `uv run pytest "tests/features/ingestion/test_waves.py::test_sample_waves_equal_serial_and_measure[kure]" -q -s`: 1개 통과
- `git diff --check`, 변경 파일의 시크릿·PST 추적 여부 확인

브라우저 검증용 Playwright는 로컬 `.venv`에만 설치했다. 실제 Outlook·COM·작업 스케줄러 등록·외부 LLM은 실행하지 않았다. 기존 옵트인 시험은 기본 실행에서 건너뛴다.

## 통합 시 남은 일

조정자의 수정 금지 지시에 따라 `docs/ARCHITECTURE.md`, `overview/`, `docs/CHANGELOG.md`, `graphify-out/`는 수정하지 않았다. 조정자는 통합 뒤 현재 구조·개요서·릴리스 이력을 동기화해야 한다. 운영 데이터 1만 통과 실제 회사 PC의 처리 시간·화면 반응성은 미측정이다. 이미 검색 가능한 데이터는 빌드의 일시정지·후속 실패 이후에도 유지되며 실패 항목은 기존 목록에서 재시도한다.
