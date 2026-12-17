# AGENTS.md

이 파일은 Claude Code와 Codex가 공유하는 공통 프로젝트 지침이다.
상세 정책과 프로젝트 정보는 담당 문서로 위임한다.

## 프로젝트 개요

<!-- 실제 확인된 목적·핵심 기능·주요 기술을 200자 이내로 요약 -->
Outlook 메일(COM·PST)을 로컬에서 수집·정규화해 하이브리드 RAG와 LLM 위키로 검색·질의응답·스레드/토픽 요약·인물 카드·회신 초안을 제공하는 1인용 이메일 매니저. Python·LangGraph·SQLite·로컬/사내 LLM 기반. P0~P3 첫 묶음(수집·색인·검색·뷰어·질문 에이전트·문서 계보·스레드 카드)과 P3 개선 단계를 마쳤다.

## 문서 맵

| 문서 | 용도 |
|---|---|
| [docs/index.md](docs/index.md) | OKF 문서 탐색 진입점 |
| [documentation-policy.md](docs/documentation-policy.md) | 문서 관리·갱신 정책 |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 현재 시스템 구조와 구현 상태 |
| [OVERVIEW_GUIDE.md](overview/OVERVIEW_GUIDE.md) | HTML 개요서 작성 규칙 |
| [overview/index.html](overview/index.html) | 사용자용 시각적 개요서 |
| [responsiveness-policy.md](docs/responsiveness-policy.md) | 응답성 지침. API·DB 조회·가져오기 작업·화면 폴링을 만들거나 고치기 전, 느림·멈춤을 고치기 전에 읽는다 |
| [SECURITY.md](docs/SECURITY.md) | 보안 정책 |
| [CHANGELOG.md](docs/CHANGELOG.md) | 릴리스 이력 |
| [GLOSSARY.md](docs/GLOSSARY.md) | 도메인 용어집 |

## 문서 탐색

- `docs/`는 OKF v0.2 번들이다.
- 문서 탐색은 `docs/index.md`에서 시작하고, 관련 폴더의 `index.md`를 따라 필요한 문서만 읽는다.
- 문서 생성·수정·삭제 시 `docs/documentation-policy.md`의 관련 규칙을 확인한다.
- HTML 개요서 작업 시 `overview/OVERVIEW_GUIDE.md`를 확인한다.
- 같은 사실을 여러 문서에서 독립적으로 관리하지 않는다.

## 환경 / 실행

- Python은 프로젝트 루트 `.venv`를 사용하며 전역 설치를 피한다.
- 다른 스택은 프로젝트 로컬 격리 환경을 사용한다.
- 설치: `uv sync`(python.org 설치본 Python 3.12.10·SQLite 3.49.1, `.python-version`과 `python-preference = "only-system"`으로 회사 PC와 맞춤, `uv.lock` 해시 고정), `cd web && npm ci`(`package-lock.json` 고정)
- 실행: `uv run mailmgr serve [--config-dir 폴더]` → http://127.0.0.1:8765 (빌드한 화면 포함). 서버를 다시 켤 때는 `serve.cmd [같은 인수]`(같은 저장소의 떠 있는 서버를 끈 뒤 실행, 끄지 않으면 `uv`가 os error 32로 실패. 서버가 종료 코드 75로 끝나면 다시 켬)
- 정기 실행: `uv run mailmgr run hourly|nightly|sync [--data-dir 폴더]` (서버가 떠 있으면 요청만 하고 끝난다)
- 답변 평가: `uv run mailmgr qa eval [--data-dir 폴더] [--qa-file 문항.json] [--followups 이어묻기.json] [--today 2026-09-04T09:00:00+09:00] [--at base|final] [--sample N --seed 1] [--repeat 3] [--judge local|external] [--report 보고서.jsonl --resume] [--rejudge 보고서.jsonl] [--endpoints "nvidia:9"]` (문항 파일은 여러 번 줄 수 있고, 생략하면 검색 평가 세트를 쓴다. 요약·정리 문항은 늘 외부 채점. `--today`를 생략하면 문항 파일 옆 `manifest.json`의 `reference_now`를 쓴다. `--at`은 시점 짝 문항의 정답 쪽. `--rejudge`에도 `--endpoints`를 함께 줄 수 있다. `--endpoints "nvidia:auto"` 또는 `"nvidia:auto(1-16)"`는 다시 보내도 실패한 호출(429·시간 초과·5xx)이나 최근 60호출 중 다시 보내 성공한 429가 15개 이상이면 칸을 하나 줄이고 빠르게 60번 성공하면 하나 늘리며, 바뀐 칸은 보고서 옆 `*.lanes.log`에 남는다. 모든 답변 채점(평가·벤치마크·`--rejudge`)은 네모트론이다: `nvidia` 연결이 있으면 `--judge local`·`external` 모두 네모트론이고 Ollama는 그 연결이 없는 PC의 대체다. 상세 기록은 `MAILMGR_QA_TRACE`가 없으면 실패한 문항만 `<data>/logs/qa-trace/eval/`에 남긴다)
- 가져오기 채점: `uv run mailmgr ingest eval --data-dir 폴더 --release 배포본폴더 [--report 보고서.json] [--base 기준보고서.json]` (배포본 PST를 가져온 데이터 폴더를 읽기만 한다. `ingest_gold_v3.json`이 있으면 먼저, 없으면 `ingest_gold_v2.json`)
- 검색 평가: `uv run mailmgr search eval [--data-dir 폴더] [--qa-file 문항.json] [--json 결과.json]`
- 읽기·탐색 벤치마크: `uv run mailmgr qa bench-explore [--data-dir 폴더] [--config-dir 폴더] --qa-file 문항.json [--select 목록.txt] --mode bare|hint [--repeat N] --report 보고서.jsonl [--resume] [--judge local|external] [--endpoints "nvidia:9"]` (문항 파일은 여러 번 지정할 수 있다). 다시 채점: `uv run mailmgr qa bench-explore --rejudge 보고서.jsonl [--rejudge 보고서2.jsonl] [--data-dir 폴더] [--config-dir 폴더] [--judge local|external] [--endpoints "nvidia:9"]`.
- 근거 찾기 벤치마크: `uv run mailmgr qa bench-semantic-search [--data-dir 폴더] [--config-dir 폴더] --qa-file 문항.json [--select 목록.txt] [--conditions-from 질문평가보고서.jsonl] [--with-explore] [--repeat N] --report 보고서.jsonl [--resume] [--judge local|external] [--endpoints "nvidia:9"]` (문항과 검색 조건 보고서는 여러 번 지정할 수 있다). 다시 채점: `uv run mailmgr qa bench-semantic-search --rejudge 보고서.jsonl [--rejudge 보고서2.jsonl] [--data-dir 폴더] [--config-dir 폴더] [--judge local|external] [--endpoints "nvidia:9"]`.
- 압축 벤치마크: `uv run mailmgr qa bench-compact [--data-dir 폴더] [--config-dir 폴더] --scenarios 시나리오.json [--prompt 지시.md] [--no-compact] [--today 2026-09-04T09:00:00+09:00] [--repeat N] --report 보고서.jsonl [--resume] [--judge local|external] [--endpoints "nvidia:9"]` (시나리오 파일은 여러 번 지정할 수 있다). 다시 채점: `uv run mailmgr qa bench-compact --scenarios 시나리오.json --rejudge 보고서.jsonl [--data-dir 폴더] [--config-dir 폴더] [--judge local|external] [--endpoints "nvidia:9"]`.
- 문항별 추적: `uv run mailmgr qa track --report 보고서.jsonl [--report …]` 또는 비교 `uv run mailmgr qa track --base 기준보고서.jsonl [--base …] --new 새보고서.jsonl [--new …] [--json 결과.json]` (끝난 `qa eval` 보고서를 다시 채점 없이 문항별로 묶고 늘 맞음·늘 틀림·흔들림, 얻음·잃음을 보인다. 파일 이름의 `*`는 명령이 펼친다)
- 인용 파서 기준선: `uv run mailmgr debug quote-snapshot [--data-dir 폴더] --out 요약.jsonl [--with-text]` → 비교 `uv run mailmgr debug quote-diff 기준.jsonl 새.jsonl [--json 결과.json]` (저장된 원본을 지금 파서로 다시 읽은 조각·머리 항목 요약. DB는 읽기만 하고, `--with-text`가 없으면 메일 글·이름·주소 없이 해시와 개수만 남긴다)
- 기존 이미지 재해석: `uv run mailmgr repair reinterpret-images [--data-dir 폴더] [--config-dir 폴더] [--endpoints "nvidia:9"]` (해석에 성공한 이미지의 요약·관련 메일 해석 문서·검색 색인도 갱신)
- 저장된 메일 속성 재디코딩: `uv run mailmgr repair redecode [--data-dir 폴더] [--config-dir 폴더] [--dry-run]` (미리 보기 뒤 서버를 끄고 적용)
- 설정 폴더: 기본 `%APPDATA%\MailManager\config`, `MAILMGR_CONFIG_DIR` 또는 공통 `--config-dir`(`serve`·`run`·`llm`·`notify`·`debug`·`repair`)로 변경한다.
- 화면 개발: `uv run mailmgr serve --dev`와 `cd web && npm run dev`를 함께 띄우고 http://127.0.0.1:5173
- 테스트: 고칠 때마다 `uv run pytest`(병렬, `slow`·`timing` 제외). 병합 전에는 더해서 `uv run pytest -m "slow and not timing"`과 `uv run pytest -m timing -n 0`(직렬). `web/`이나 화면이 부르는 API를 바꿨으면 병합 전에 브라우저 시험 전체도 돌린다(약 10분): `cd web && npm run build` 뒤 `MAILMGR_TEST_BROWSER=1 PLAYWRIGHT_BROWSERS_PATH=0 uv run pytest -n 0 -m "slow or not slow" -k browser`. 한 파일을 표시와 상관없이 돌릴 때는 `uv run pytest -m "slow or not slow" 경로` ([시험 단계](docs/exec-plans/2026-11-18-test-tiers.md)). 옵트인: 실제 Outlook 시험은 사본 PST만 붙이며 `MAILMGR_TEST_OUTLOOK=1`, 로컬 LLM 시험(등재 판정·이미지 텍스트화·첨부 요약)은 `MAILMGR_TEST_LLM=1`, 실제 임베딩 모델 시험은 `MAILMGR_TEST_EMBED=1`, 실제 작업 스케줄러 시험(시험 전용 이름)은 `MAILMGR_TEST_SCHEDULER=1`, 화면 브라우저 시험은 `MAILMGR_TEST_BROWSER=1`일 때만 돈다(처음 한 번 `PLAYWRIGHT_BROWSERS_PATH=0 uv run playwright install chromium`으로 Chromium을 `.venv` 안에 받는다)
- lint: `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `cd web && npm run lint`
- type-check: `uv run mypy`, `cd web && npm run typecheck`
- 화면 빌드: `cd web && npm run build`
- `poc/` 스크립트의 의존성(pypff, torch 등)은 lock에 없다. 다시 돌릴 때만 `uv pip install`로 넣는다.
<!-- 확정된 프로젝트별 실행·빌드·테스트 명령만 기록 -->

## 핵심 운영 규칙

- 요구사항·외부 동작·아키텍처·보안·주요 설계 변경 시 docs-first를 적용한다.
- 잘못된 구현에 맞춰 요구사항을 임의로 낮추지 않는다.
- 코드에서 자명한 내용보다 설계 근거(Why)와 수용 기준을 기록한다.
- 주요 구조·기능·데이터 흐름·구현 상태 변경 시 실제 코드 확인 → `docs/ARCHITECTURE.md` → `overview/` 순서로 동기화한다.
- `ARCHITECTURE.md`는 초급 개발자를 위한 현재 구조 설명서이며 HTML 개요서의 정보 원본이다.
- 프로젝트 목적·핵심 기능·주요 기술이 달라지면 프로젝트 개요를 재검토한다. 본문은 항상 200자 이내로 유지하고 기존 내용을 압축·교체한다.
- 문서 추가·삭제·이동 시 해당 OKF `index.md`의 탐색 링크를 갱신한다.
- 헥사고날·클린 아키텍처: 도메인 로직을 UI·DB·외부 API 등 외부 구현으로부터 격리한다. 소스 코드의 의존성은 내부 정책을 향하며, 내부 계층은 외부 구현을 직접 참조하지 않는다. 계층 간 연결은 필요에 따라 포트(인터페이스)와 어댑터로 구성한다.
- 실용적 적용: 책임 분리와 테스트 용이성을 우선하되, 프로젝트 규모에 불필요한 계층·추상화·인터페이스를 강제하지 않는다.
- 사용자에게 인폼을 주거나, 사용자의 응답을 요구할때는 반드시 한국어를 쓴다.

## 작업 완료 검증

- 관련 테스트와 정의된 lint/build/type-check를 실행한다.
- 코드·문서·HTML 개요서의 정합성을 확인한다.
- 관련 문서의 OKF 형식과 인덱스 링크를 확인한다.
- `git diff` 및 시크릿 유출 여부를 확인한다.
- 검증하지 못한 항목은 명시한다.
