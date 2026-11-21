---
type: Execution Plan
title: "질문 탭 채팅 UI 개편 실행 계획"
description: 질문 탭을 일반적인 AI 채팅 화면으로 바꾸고 실행 과정을 SSE로 실시간 표시하는 작업의 단계별 체크리스트. 에셋 후보 조사와 사용자 선택, 문서 확정, 백엔드 사건·SSE·게이트웨이 스트리밍, Tailwind v4·shadcn 기반, prompt-kit 화면, PWA, 검증과 전달
status: completed
last_updated: 2026-11-21
---

# 질문 탭 채팅 UI 개편 실행 계획

> **실행 방식**: P3 개선 단계와 같다. 조사와 구현은 Orca 워커(기본 codex `gpt-6.2-sol`, effort high)가 자기 worktree에서 하고, 조정자(Claude Code)는 문서·검토·검증·병합을 맡는다. 진행은 체크박스(`- [ ]`)로 표시한다.

**목표**: [질문 탭 채팅 UI 개편 설계](../design-docs/qa-chat-ui-design.md)를 구현한다. 질문 탭이 일반적인 AI 채팅 화면처럼 보이고, 실행 과정이 생기는 대로 보인다.

**명세와 설계**: [질문 탭 명세](../product-specs/agent-qa-spec.md)(화면, 수용 기준 2026-11-21 변경), [채팅 UI 개편 설계](../design-docs/qa-chat-ui-design.md), [질문 탭 설계](../design-docs/agent-qa-design.md)(실행 관리, API, 실행 과정과 상세 기록).

**워커 배정**(U1에서 확정): 통합 브랜치 `qa-chat-ui`에서 워커마다 자기 worktree·브랜치를 만들고, 조정자가 검토한 뒤 통합 브랜치에 합친다.

| 워커 | 작업 | 시작 조건 | 고치는 곳 |
|---|---|---|---|
| A (codex) | U2 백엔드 사건·SSE·이름 바꾸기, U3 게이트웨이 스트리밍 | U1 끝 | `src/mailmgr/features/qa`, `src/mailmgr/core/llm`, `src/mailmgr/app/qa*.py`, `tests/` |
| B (codex) | U4 디자인 기반 | U1 끝(A와 동시) | `web/`(질문 탭 화면 코드는 건드리지 않음), `tests/`의 기존 화면 브라우저 시험 |
| C (codex, B를 이어서) | U5 질문 탭 화면, U6 PWA | A·B를 통합 브랜치에 합친 뒤 | `web/`, `tests/features/qa/test_browser.py`, 서버 정적 응답 MIME(필요하면) |

**구조**: 에셋 후보 조사(U0, 확인 지점 1) → 문서 확정(U1) → 백엔드 사건·SSE(U2) → 게이트웨이 스트리밍(U3) → 디자인 기반(U4) → 질문 탭 화면(U5) → PWA(U6) → 검증·브라우저 확인·병합·전달(U7, 확인 지점 2).

## 시작 조건과 범위

- 기준 코드는 `master`의 `8b89a99`(P3 개선 병합)다. 통합 브랜치 `qa-chat-ui`를 U1 끝에 그 `master`에서 만든다.
- U0은 보고서만 만들고 저장소를 고치지 않는다. U2 이후 구현은 U1 문서가 확정된 뒤 시작한다.
- 에이전트 동작(그래프, 도구, 프롬프트, 제출 관문, 근거 확인)은 바꾸지 않는다. 그래서 답변 평가 재측정은 하지 않는다. 사건을 내는 코드가 그래프 결과를 바꾸지 않는지는 기존 질문 탭 시험으로 확인한다.

### 다루지 않는 것

- 다른 화면의 스타일 교체(다음 작업), 상단 탭 막대의 다크 모드
- 답을 일반 글로 쓰게 하는 메인 프로토콜 변경(로컬 Ollama에서 초안 글자 단위 스트리밍에 필요, 재측정이 필요해 범위 밖)
- 서비스 워커, Electron, 답 다시 생성, 피드백 버튼

## 공통 제약

[P3 첫 묶음의 공통 제약](phase-3-ingest-structuring.md#공통-제약) 중 브랜치, 설치(`uv sync`, `npm ci`, lock 고정), 시험은 로컬·가짜 모델만, 모듈 경계, 워커는 `docs/`를 고치지 않음, 시험 먼저, graphify, 완료 보고를 따른다. 다른 점만 적는다.

- **복사한 코드**: 파일 머리에 원본 저장소·경로·커밋을 적고 `web/THIRD_PARTY_NOTICES.md`에 고지를 모은다. 동작에 필요한 만큼만 고치고 고친 곳에 이유를 적는다.
- **외부 요청 0건**: 런타임에 CDN·웹 글꼴·외부 아이콘을 부르지 않는다. 브라우저 시험으로 확인한다.
- **기존 화면 보호**: 질문 탭 밖의 화면 모양이 바뀌면 안 된다. 기존 브라우저 시험이 그대로 통과해야 한다.
- **워커 시험 병렬 수**: `pytest -n 4` 이하.

## 작업

### U0. 에셋 후보 조사 (워커, 보고서만)

- [x] Orca codex 워커가 웹에서 후보를 찾아 보고서를 만든다. 저장소를 고치지 않는다.
  - 다크 우선 shadcn 테마 2~3개(tweakcn 등 공개 테마). 테마마다 CSS 변수 값(라이트·다크), 미리보기 화면 주소, 라이선스
  - 한글 글꼴 후보(예: Pretendard, 그 밖의 OFL 글꼴). 라이선스, 앱에 넣을 파일 크기(가변·부분 집합), 숫자·영문 모양
  - 아이콘: lucide 기본, 대안이 있으면 비교
  - prompt-kit 밖의 보완 부품: 사이드바 대화 목록, 출처 패널, 크기 조절 경계(resizable) 등 MIT 블록
  - 모든 후보에 출처 URL과 라이선스
- [x] **확인 지점 1**: 사용자가 테마·글꼴·보완 부품을 고른다. 고른 것을 설계 문서 "디자인 기반" 절에 적는다.

### U1. 문서 확정 (조정자)

- [x] 설계 문서에 U0 선택을 반영하고 `status: accepted`로 바꾼다.
- [x] 질문 탭 설계의 화면 절과 "실행 중" 폴링 설명을 새 설계를 가리키게 줄이고, API 표에 새 요청을 더한다.
- [x] 기술 스택 설계에 Tailwind v4·shadcn·prompt-kit을 더한다.
- [ ] 이 계획의 작업별 워커 지시를 확정하고 사용자에게 보인다. 통합 브랜치 `qa-chat-ui`를 만든다.

### U2. 백엔드: 실행 사건과 SSE (워커)

- [x] 러너가 턴마다 사건 목록(메모리)을 두고, 노드 진행·모델 호출·도구 시작·끝·초안·되돌림·근거 확인·토큰·끝 사건을 낸다. 도구 결과 원문은 넣지 않는다.
- [x] 턴이 끝날 때 `process.events`로 저장한다(500개, 초안 200,000자 한도, `truncated`). 다시 시도하면 비운다.
- [x] `GET /api/qa/turns/{id}/events?after=`(SSE, 15초 유지 줄, `end`에서 닫기, 동시 4개·넘치면 429), `GET /api/qa/turns/{id}?after=`에 `events`.
- [x] `PATCH /api/qa/conversations/{id}`(이름 바꾸기, 1~100자, `updated_at` 유지).
- [x] 시험: 사건 순서와 내용(가짜 모델로 되돌림 ①②③·근거 확인 뺌·한도 마무리 경로), 저장·다시 열기, SSE 이어받기(`after`, `Last-Event-ID`), 연결 수 제한, 중지·서버 재시작 중 사건, 이름 바꾸기 검사. 기존 질문 탭 시험 전부 통과(그래프 결과 불변).

### U3. 게이트웨이 스트리밍 (워커)

- [x] 게이트웨이 `call`에 `on_delta`를 더한다. OpenAI 호환·Claude API는 스트리밍으로 도구 인자 조각을 모으고, `submit_answer`의 `answer` 글을 받는 도중에 해석해 넘긴다. JSON 도구 방식은 응답 글에서 같은 방법으로 꺼낸다. Ollama 표준 도구 호출과 CLI 연결은 스트리밍하지 않는다(한 번에).
- [x] 재시도 때 `reset` 표시, 토큰·실행 기록·RPM은 지금과 같게 센다.
- [x] 시험: 가짜 OpenAI 호환·Claude 서버로 조각 도착과 이어 붙인 글 = 최종 `answer`, 이스케이프(`\n`, `\"`, `\uXXXX`)가 조각 경계에 걸린 경우, 중간 끊김·재시도, 스트리밍을 받지 않는 서버. 옵트인 로컬 시험(`MAILMGR_TEST_LLM=1`)으로 Ollama 한 번에 도착.

### U4. 디자인 기반 (워커)

- [x] `tailwindcss` v4, `@tailwindcss/vite`, shadcn(`components.json`, `@/` 별칭, `cn`), 필요한 기본 부품, `lucide-react`, `use-stick-to-bottom`, U0에서 고른 글꼴 파일.
- [x] CSS 층 순서(`legacy` 맨 아래), 범위를 좁힌 preflight 사본(`.qa-root`), 토큰(`:root`·`.dark`), `@custom-variant dark`, 포털 대상 지정.
- [x] 시험: 기존 화면 브라우저 시험 통과, 빌드·lint·typecheck, 외부 요청 0건.

### U5. 질문 탭 화면 (워커)

- [x] prompt-kit 컴포넌트를 복사하고 고지를 단다.
- [x] 사이드바(날짜 묶음, 실행 중, 이름 바꾸기·삭제, 접기, 테마 전환, 상세 기록 표시), 채팅 열(질문 말풍선, 과정 영역, 확정 답변, 안내·토큰 줄, 복사, 출처 N개), 입력창(자동 높이, Enter·Shift+Enter·한글 조합, 보내기↔중지), 자동 스크롤과 "아래로", 출처 패널(목록·뷰어, 끌어서 너비, Escape), 좁은 화면 서랍.
- [x] 과정 영역: 사건으로 줄 그리기, 8줄 넘는 초안 접기, 지난 턴 접기, 옛 턴은 `process.nodes`·`steps`로 대신, 상세 기록이 켜졌을 때만 결과 원문.
- [x] SSE 연결과 폴링 대신(끊김 → 1초 폴링, 10초마다 SSE 재시도), 새로 고침·탭 이동 뒤 이어 보기.
- [x] 시험: 질문 탭 브라우저 시험을 새 화면에 맞게 다시 쓰고, 설계의 검증 기준을 시험으로 옮긴다.

### U6. PWA (워커)

- [x] `manifest.webmanifest`, 아이콘 192·512(마스크 가능), `index.html` 연결, 정적 응답의 MIME 확인.
- [x] 시험: manifest 응답과 형식, Edge 설치 가능 조건(조정자가 브라우저로 확인).

### U7. 검증, 브라우저 확인, 병합, 전달 (조정자)

- [x] 전체 검증: pytest 기본·slow·timing, ruff·format·lint-imports·mypy, web lint·typecheck·build, 옵트인 로컬 모델 시험.
- [x] 문서 동기화: `ARCHITECTURE.md`, `overview/`, `CHANGELOG.md`, 회사 PC 확인 항목(브라우저 버전 Edge 111 이상, PWA 설치, 질문 탭 SSE).
- [x] `graphify update .`, 유출 검사.
- [x] **확인 지점 2**: 사용자가 브라우저로 확인하고 승인한다. 승인 뒤 `master`에 병합(push 없음), 회사 전달 묶음과 README 갱신(PWA 설치 방법).

## 진행 기록

- **2026-11-21 완료**: `master`에 병합(`52b39c3`, push 없음). 회사 전달 README에 "6. 이번 갱신: 질문 탭 채팅 UI"(화면 안내·메인 모델 고르기·Edge 111+·앱으로 설치)를 더했다. 메일은 보내지 않았다. 남은 일: 회사 PC 확인 I. 32~35.
- **2026-11-21 U7**(조정자). 사용자 요청으로 입력창에 메인 에이전트 모델 고르기를 더했다(`1a36832`, 설계·명세 먼저). 문서 동기화: `ARCHITECTURE.md`(웹 UI·질의응답 에이전트 실행 사건·질문 탭 흐름·구현 상태 표), 개요서(웹 UI 카드·질문 탭 흐름·저장 · 화면 노드·상태 표·상단 배지), `CHANGELOG.md`, 회사 PC 확인 I. 32~35(Edge 111+·글꼴 외부 요청 0·SSE/폴링·사내 모델 스트리밍과 토큰·PWA 설치). 검증: pytest 기본·slow·timing, ruff·format·lint-imports(3 kept)·mypy(216 파일), web lint·typecheck·build, 브라우저 시험 전체, 옵트인 `MAILMGR_TEST_LLM=1` Ollama 스트리밍 시험 통과. `graphify update .`. 유출 검사: `master` 대비 81파일에 시크릿·샘플·회사 주소 없음, 바깥 주소는 lock 레지스트리·라이선스 출처·시험용 가짜 주소뿐이고 빌드 결과물에 CDN 없음. 사용자가 확인용 서버(샘플 사본 `data-v11-browse`)로 화면을 보고 U7 진행을 승인했다.
- **2026-11-21 U5·U6 병합**(`20533da`, 워커 C 작업 `2b66c66`, codex). prompt-kit 원본 커밋 `5a94966`에서 9개 컴포넌트 복사, 사이드바(`qa-sidebar.tsx`), 과정 영역(`qa-process.tsx`), 채팅 열·출처 패널·입력창(`ask.tsx`), SSE와 폴링 대신, manifest와 아이콘(서버 MIME은 이미 `application/manifest+json`). 워커가 되돌림 건수 표시를 물어 와 조정자가 `draft` 사건에 `unsourced_count`·`missing`을 더했다(`5590639`). 조정자 검토 수정: 모델 대기 줄을 부른 단계 이름으로, 초안 번호를 턴 안 순서로, 도구 이름 줄의 "실행 중" 중복 제거. 검증(조정자, 병합 뒤): 기본·slow·timing pytest, ruff·format·lint-imports·mypy, web lint·typecheck·build, 브라우저 시험 전체 통과. 샘플 사본(`data-v11-browse`)에서 실제 로컬 모델 질문 1개로 SSE 실시간 표시(단계·도구 줄·초안·근거 확인 결과)와 끝난 턴 다시 그리기를 확인했다.
- **2026-11-21 U2·U3 병합**(`04fdc45`, 워커 A 작업 `c55ac30`·`e10eb30`, codex). 사건 버퍼(`features/qa/events.py`), 그래프·러너의 사건 내기(관찰만, 그래프 결과 불변), 끝날 때 `process.events` 저장과 넘침 규칙, SSE(`/turns/{id}/events`, 동시 4개), 폴링 `?after=`, 이름 바꾸기 API, 게이트웨이 `on_delta`(OpenAI 호환·Claude API 스트리밍, `submit_answer`의 `answer` 점진 해석, 스트리밍 거부 시 일반 전송으로). 워커가 찾은 설계 빈틈(되돌린 초안의 출처 메일을 지워도 대화가 남음)은 턴이 읽은 근거 메일 전체를 `qa_turn_mail`에 저장하고 경합 시 `source_gone`으로 글을 비우게 해 메웠다(설계·SECURITY 갱신 `85e60c4`). 조정자 검토에서 사용자 지정 주소의 OpenAI 호환 연결이 스트리밍 때 사용량을 요청하지 않아 토큰이 0이 되는 결함을 찾아 고치게 했다(`stream_usage=True`, 가짜 서버는 요청할 때만 사용량을 보냄). 검증(조정자, 병합 뒤): 기본 pytest, slow, ruff·format·lint-imports·mypy, 브라우저 시험 모두 통과. 워커: 옵트인 Ollama 스트리밍 시험 1개 통과(도구 호출 한 번에 도착).
- **2026-11-21 U4 병합**(`54a9e59`, 워커 B 작업 `d35588c`~`b0563a5`, codex). Tailwind 4.3.5·`radix-ui` 1.8.1·react-resizable-panels 4.24.1 등을 lock에 고정, shadcn Radix판 13개 부품(원본 커밋 `45bbf9b`), 기존 CSS를 `legacy` 층으로, preflight 사본은 `.qa-root` 아래로, Neutral 토큰은 원본과 라이트 32·다크 31개 대조. 글꼴은 배포 파일 그대로(Pretendard v1.3.9 2,057,688B, JetBrains Mono v2.304 92,164B, SHA-256은 워커 보고서). `AskView`를 `QaRoot`로 감싸고 테마 전환을 임시로 붙였다. 기존 화면 스크린샷 차이는 검색·설정·초기 구축 0, 메일함 21·뷰어 28픽셀(채널 차 1/255, 둥근 테두리 반올림). 빌드 gzip은 글꼴 빼고 172,590 → 221,735B. 검증(워커): 기본 pytest 2091 통과, 브라우저 68 통과·2 건너뜀, web·ruff·mypy·lint-imports 통과. 조정자가 병합 뒤 web lint·typecheck·build, 기본 pytest, 브라우저 시험을 다시 돌려 통과(픽셀 비교 시험은 기준 이미지가 없어 건너뜀). **선행 결함**: 개발 환경에 playwright가 없어 브라우저 시험이 그동안 건너뛰어졌고, 그사이 생긴 결함 셋(질문 탭 900px에서 상단 막대 넘침, 에이전트 단계 수 6→7, 탭 전환 대기 경쟁)과 낡은 단언 둘을 따로 커밋해 고쳤다. 앞으로 병합 전 검증에 `MAILMGR_TEST_BROWSER=1 uv run --with playwright pytest -k browser`를 넣는다.
- **2026-11-21 에셋 선택(확인 지점 1)**: U0 보고서(`.superpowers/qa-chat-ui-assets/report.md`, 커밋하지 않음)와 6화면 비교(`preview.html`, 외부 요청 0건을 조정자가 브라우저로 확인)를 보고 사용자가 모두 추천대로 골랐다: 테마 shadcn Neutral(MIT), 본문 Pretendard Variable 전체(OFL, 약 1.96MiB), 코드 JetBrains Mono Regular(OFL, 약 90KiB), 아이콘 lucide-react(ISC), 보완 부품 shadcn Sidebar(sidebar-07 행 메뉴)·Resizable + react-resizable-panels 4.x·HoverCard(MIT). JSON 키별 접기 뷰어는 보류. SUIT는 한글 2,668자뿐이라, Caffeine은 다크 테두리가 약하고 Apache-2.0이라 뺐다.
- **2026-11-21 설계**: 사용자와의 문답으로 결정을 정했다(설계 문서 "결정 요약"). 로컬 Ollama(`0.40.15`, `gemma4:e4b`)에 `stream: true`와 도구 하나로 요청해 보니 `submit_answer` 호출이 생성이 끝난 6.65초에 한 조각으로 왔다. 그래서 기본 연결에서는 초안이 시도마다 한 번에 나타나고, 글자 단위 초안은 OpenAI 호환·Claude API 연결에서만 된다(설계 문서 "게이트웨이 스트리밍").
