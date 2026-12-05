---
type: Design
title: 질문 탭 채팅 UI 개편
description: 질문 탭을 일반적인 AI 채팅 화면(상시 사이드바, 가운데 채팅 열, 필요할 때 여는 출처 패널)으로 바꾸고, 실행 과정을 SSE로 실시간 표시하며, Tailwind v4·shadcn 디자인 기반과 prompt-kit 컴포넌트를 들이는 방법
status: accepted
last_updated: 2026-12-05
---

# 질문 탭 채팅 UI 개편

[질문 탭 설계](agent-qa-design.md)의 [화면](agent-qa-design.md#화면) 절과 "실행 중" 폴링을 대체하는 설계다. 에이전트 그래프, 도구, 근거 장부, 근거 확인, 저장 구조는 그대로다. 결정은 2026-11-21 사용자와의 문답(grilling)에서 정했고, 실행 상태는 [실행 계획](../exec-plans/qa-chat-ui.md)에 둔다. 질문 탭 설계의 화면 절은 이 문서를 가리키고, 새 화면에서도 그대로인 규칙(답변 렌더링, 출처, 근거 강조, 안내)만 남겼다.

## 목표와 범위

- **목표**: 질문 탭을 흔히 쓰는 AI 채팅 화면처럼 보이고 움직이게 한다. 모델이 지금 무엇을 하는지(도구 호출, 초안, 되돌림, 근거 확인)를 생기는 대로 보여 기다림을 줄인다.
- **범위**: 질문 탭 안만 바꾼다. 앱 전체 스타일 교체는 예정이며, 이번에 설치하는 디자인 기반을 그때 그대로 쓴다. 상단 탭 막대와 다른 화면은 이번에 바꾸지 않는다.
- **넣지 않는 것**: 답 다시 생성, 좋아요·싫어요, 메시지 편집, 서비스 워커(오프라인 캐시), Electron.

## 결정 요약 (2026-11-21)

| 주제 | 결정 | 이유 |
|---|---|---|
| 앱 형태 | 웹 유지. PWA 설치 정보(manifest·아이콘)만 더해 Edge "앱으로 설치"로 별도 창을 쓴다 | 서버·Outlook COM·스케줄러가 이미 Python 쪽에 있다. Electron은 회사 전달 묶음이 150MB 넘게 커지고 서명 없는 exe가 사내 보안에 막힐 수 있다. 127.0.0.1은 안전한 출처로 취급되어 PWA 설치가 된다 |
| 레퍼런스 | [prompt-kit](https://github.com/ibelick/prompt-kit)(MIT) 컴포넌트를 거의 그대로 복사한다 | React 19·Tailwind v4, AI SDK에 묶이지 않은 표시 전용 파일이라 우리 상태(턴·사건·출처)에 바로 붙는다. assistant-ui는 1.0 이전이라 API가 자주 바뀌고 런타임 추상화가 낀다. Vercel AI Elements는 2026-11 말 지원 종료, Open WebUI·LobeChat은 라이선스 제약, chatbot-ui는 2024년 이후 멈춤 |
| 디자인 기반 | Tailwind v4 + shadcn을 앱 전체의 새 기반으로 설치하고 질문 탭부터 적용 | 그대로 가져오려면 둘 다 필요하다. 나중에 다른 화면을 옮길 때 다시 설치하지 않는다 |
| 테마 | 라이트가 기본. 다크·라이트·시스템 전환, 선택은 브라우저(localStorage)에 저장 | 2026-11-26 e2e 뒤 다른 탭과 기본 색상을 맞췄다(아래 구현 정책) |
| 화면 배치 | 상단 탭 아래 전체 높이. 왼쪽 상시 사이드바(접기), 가운데 채팅 열(약 760px), 오른쪽 출처 패널(출처 번호를 누르면 열림) | 지금 40:60 고정 3열은 채팅 열이 좁다. 원문은 필요할 때만 연다 |
| 실시간 표시 | 실행 과정을 사건 단위로 흘려보낸다. 아무것도 지우지 않고, 긴 항목만 접는다 | 사용자 결정. 확정 답변은 지금처럼 근거 확인을 통과한 단위만 보인다 |
| 전달 | SSE(`text/event-stream`), 끊기면 1초 폴링으로 대신 | 사용자 결정 |
| 작은 기능 | 답 복사, 대화 이름 바꾸기, 아래로 스크롤 버튼, 보내기↔중지 버튼 | prompt-kit에 있고 작다 |

## 채팅 내역과 서브에이전트 보기 (2026-12-05)

- 메인 에이전트의 글과 근거 확인 전 초안은 실제 도착 순서대로 채팅에 쌓는다. 조각을 보내는 연결은 받는 대로 표시하고, 초안이 되돌려지면 사유와 함께 남긴다. 근거 확인을 마친 답변은 기존 Markdown·출처 규칙으로 표시한다.
- 도구와 스킬은 한 줄에 작업 이름과 상태를 표시하고 입력 인자와 결과 요약은 펼쳐 본다. 직접 실행한 스킬은 서버에서 지시를 적용했을 때, 자동 스킬은 `read_skill`을 부를 때 표시한다. `/reply`는 사용자가 직접 부른다.
- 근거 찾기·읽기 탐색 호출은 상세 보기를 연다. 메인이 맡긴 요청, 내부 검색·도구 실행, 표시 가능한 모델 글과 결과 요약을 시간순으로 읽는다. 넓은 화면에서는 옆에, 좁은 화면에서는 전체 화면 서랍에 열며 후속 질문은 메인 입력창에 보낸다.
- 같은 턴의 SSE에 `skill_activated`와 `subagent_step`·`subagent_text`·`subagent_result`를 더한다. 하위 이벤트에는 상위 도구 호출 ID(`parent_id`)가 있어 병렬 실행을 구별한다. 탐색으로 넘어간 검색도 같은 호출 아래에 표시한다. 턴을 마칠 때 메일 관찰과 실행 사건 수집을 먼저 멈추고, 출처 확인과 삭제 대상 본문 정리를 마친 뒤 종료 사건을 한 번 보낸다. 이전 기록은 저장된 호출 인자와 턴 집계까지 표시한다.
- 시스템 프롬프트, 스킬 지시 원문, 읽은 메일·파일의 도구 결과 원문은 채팅 내역에 싣지 않는다. 하위 이벤트의 글과 인자는 길이를 제한하고 일반 텍스트로 표시한다. 공간이 부족하면 하위 이벤트부터 줄인다. 탐색에서 읽은 메일과 검색 모델의 메모·재작성에 쓰인 메일은 인용 여부나 병렬 호출 결과와 별개로 턴에 연결한다. 근거 삭제로 무효가 된 턴에서는 하위 모델 글과 인자를 지운다.
- 도구 실행을 전부 줄로 펼치는 방식은 답변을 밀어낸다. 완료 상태만 채팅에 남기고 상세 패널을 두면 실행 중에도 메인 대화와 개별 작업을 오갈 수 있다. [Claude Desktop 내역 보기](https://code.claude.com/docs/en/desktop#switch-view-modes) 및 [백그라운드 작업](https://code.claude.com/docs/en/desktop#watch-background-tasks)의 표시 방식을 참고한다.

## 화면

### 배치

- **높이**: 상단 탭 막대 아래 남은 높이 전체(`100dvh - 탭 막대`)를 쓴다. 페이지 자체는 스크롤하지 않고 사이드바·채팅 열·출처 패널이 각자 스크롤한다.
- **사이드바(왼쪽, 약 260px)**: 위에 "새 대화", 아래에 날짜 묶음(오늘 · 어제 · 지난 7일 · 지난 30일 · 그 이전, `updated_at` 기준)의 대화 목록. 행마다 실행 중 표시와 메뉴(이름 바꾸기, 삭제 → 확인). 맨 아래에 테마 전환과 "상세 기록 켜짐" 표시. 접기 버튼으로 아이콘 막대만 남긴다(상태는 localStorage).
- **채팅 열(가운데, 최대 약 760px, 가운데 정렬)**: 턴마다 사용자 질문(오른쪽 말풍선) → 과정 영역 → 확정 답변(왼쪽, 말풍선 없음) → 안내·도구 막대(복사, 이 답변의 출처 N개). 아래에 고정된 입력창.
- **출처 패널(오른쪽)**: 평소 닫힘. 출처 번호·"출처 N개"를 누르면 열린다. 안에 지금의 출처 목록(공통 메일 목록 행, 조회 조건, 계산)과 메일 뷰어(`ViewerContent embedded`)를 위아래(목록 위 약 1/3, 뷰어 아래)로 둔다. 너비는 화면의 약 45%이며 경계를 끌어 바꿀 수 있다. 닫기 버튼과 Escape로 닫는다. 근거 강조, 새 창에서 열기, 이미지 확대, 사라진 출처 표시는 지금 동작을 그대로 쓴다.
- **좁은 화면(900px 미만)**: 사이드바는 왼쪽 서랍(Sheet), 출처 패널은 오른쪽 전체 화면 서랍으로 연다. 입력창은 가상 키보드 위에 남긴다.

### 입력창

- 자동으로 높이가 느는 글 상자(최대 약 8줄), 2,000자 제한과 남은 글자 표시.
- **Enter로 보내기, Shift+Enter 줄바꿈. 한글 조합 중(`isComposing`)의 Enter는 보내지 않는다.**
- 실행 중에는 보내기 버튼이 중지 버튼으로 바뀐다. 실행 중 입력은 쓸 수 있지만 보낼 수는 없다(서버가 409를 준다).
- 실패·중지된 마지막 턴에는 "다시 시도"를 그 턴 아래에 둔다.
- **메인 에이전트 모델 고르기**(2026-11-21 사용자 요청): 입력창 아래 줄에 지금 메인 에이전트(`qa_main`)의 "모델 · 연결"을 보이고, 누르면 등록된 모델 목록(`GET /api/llm/models`, 연결별로 묶음)에서 고르는 메뉴를 연다. 고르면 `PUT /api/llm/stages/qa_main` `{endpoint, model}`로 저장한다(설정 → 에이전트 탭의 단계 편집과 같은 저장, 다른 값·다른 여섯 단계는 그대로). 다음 질문부터 적용되며, 실행 중에는 고를 수 없다. 저장 실패는 입력창 위에 알린다. 목록이 비면 "설정 → LLM 연결에서 모델을 추가하세요"를 보인다. 지금 모델은 단계 하나만 읽고(`GET /api/llm/stages/qa_main`, 2026-12-04: 전체 목록은 프롬프트까지 담아 무거웠다), 모델 목록과 함께 화면에 기억해 탭을 다시 열 때 받지 않는다. `/api/health`의 `config_version`이 바뀌거나 화면에서 무엇이든 고치는 요청이 나가면 기억을 버린다.
- **문맥 표시와 압축**(2026-12-01 사용자 요청): 모델 고르기 옆에 문맥 사용량·자동 압축까지 남은 양과 [압축] 버튼을 둔다. 턴 누적 토큰 줄은 화면에서 뺐다. 규칙은 [질문 탭 문맥 관리](qa-context-management-design.md#화면).

### 스크롤

- 새 사건·답변이 오면 아래로 따라간다. 사용자가 위로 올려 읽는 중이면 따라가지 않고 "아래로" 버튼을 띄운다(`use-stick-to-bottom`).
- 대화를 열면 마지막 턴으로 간다.

### 과정 영역

턴마다 질문 아래에 실행 사건을 생기는 순서대로 한 줄씩 쌓는다. prompt-kit의 `Steps`·`Tool`·`Text Shimmer`를 바탕으로 한다.

| 줄 종류 | 보이는 내용 | 접힘 |
|---|---|---|
| 단계 | 질문 준비(이전 대화 요약 포함), 근거 확인 시작·끝, 마무리(한도 도달) | 접지 않음 |
| 도구 호출 | 상태 아이콘(실행 중 회전, 완료, 실패, 같은 조건 재호출), 한글 이름, 핵심 인자(검색어·메일 번호·보기 등), 결과 요약(근거 N개, N통, 다시 검색 N회), 걸린 시간, 서브 에이전트 도구는 입력·출력 토큰, 코드가 대신 부른 검색은 "자동" | 인자 JSON은 접힘. 결과 원문은 상세 기록이 켜져 있을 때만 펼침 아래에 보인다(`/trace`) |
| 초안 | 메인 모델이 `submit_answer`로 낸 답 글. "근거 확인 전 초안 N" 표시와 함께 글자 그대로(Markdown으로 그리지 않음) | 8줄을 넘으면 처음 몇 줄과 "펼치기" |
| 되돌림 | 제출 관문 사유: 출처 없는 문장 N개, 근거를 찾지 않아 자동 검색, 빠진 항목 N개. 형식 오류·도구를 글로 씀 교정 | 사유 상세는 접힘 |
| 근거 확인 결과 | 남긴 단위 N개, 뺀 문장과 이유 | 뺀 문장 목록은 접힘 |

- **지우지 않는다**: 되돌려진 초안도, 뺀 문장도 과정 영역에 남는다. 확정 답변이 오면 그 아래에 따로 보인다.
- 모델 호출을 기다리는 동안 맨 아래 줄에 반짝이는 "메인 에이전트 생각 중 · N초"(Text Shimmer)를 보인다.
- **접기 규칙**: 메인 글은 채팅에 이어서 보인다. 도구·스킬은 한 줄로 표시하고 인자와 결과를 펼쳐 볼 수 있다. 생각과 긴 초안은 각 항목 안에서 접는다.
- 과정 영역의 글은 모두 글자 그대로 그린다. 링크·이미지·HTML을 만들지 않는다.

### 확정 답변

- 지금의 `AnswerMarkdown`(허용 요소만, `#cite-` 링크만 출처 번호, 검사한 이미지 주소만)을 그대로 쓰고 모양만 새 테마로 바꾼다. 출처 번호는 prompt-kit `Source` 칩 모양으로 바꾸되, 마우스를 올리면 메일 제목·보낸 사람·근거 문장 앞부분을 보이고(HoverCard), 누르면 출처 패널을 연다.
- 안내(뺀 건수, 확인하지 못한 것, 키워드 검색만, 한도 도달, 모름과 찾아본 조건)는 지금 내용 그대로 답변 아래에 둔다. 토큰 누적 줄은 2026-12-01부터 보이지 않는다([질문 탭 문맥 관리](qa-context-management-design.md#화면)).
- **복사**: 답변 Markdown을 클립보드에 넣는다. `#cite-` 링크는 `[n]` 글자로 바꾼다.

### 이름 바꾸기

- 사이드바 메뉴의 "이름 바꾸기"가 행을 글 상자로 바꾼다. Enter 저장, Escape 취소, 1~100자.

## 디자인 기반

### 설치하는 것

- `tailwindcss` v4와 `@tailwindcss/vite`, shadcn(`components.json`, `@/` 경로 별칭 → `web/src`, `cn` = `clsx` + `tailwind-merge`)
- shadcn 기본 부품(**Radix판**, `registry/new-york-v4`, 원본 커밋 하나로 고정. Base UI판과 섞지 않고 최신 CLI 기본값을 그대로 받지 않는다): button, input, separator, skeleton, collapsible, hover-card, dropdown-menu, scroll-area, sheet, tooltip, textarea, sidebar, resizable(필요한 것만, `web/src/components/ui/`). 애니메이션 유틸 `tw-animate-css`
- 보완 부품(2026-11-21 선택): 대화 목록은 shadcn Sidebar와 sidebar-07 블록의 행 메뉴 구조(메뉴를 이름 바꾸기·삭제로 바꾸고, 팀 전환·계정 메뉴·쿠키 저장·Ctrl+B 전역 단축키는 가져오지 않음), 출처 패널 너비는 shadcn Resizable + `react-resizable-panels` 4.x(`Group`·`Panel`·`Separator` API), 인용 미리보기는 shadcn HoverCard
- prompt-kit 컴포넌트: chat-container, scroll-button, prompt-input, message, markdown(표시 틀만, 렌더링은 기존 `markdown.tsx`), tool, steps, text-shimmer, loader, source(`web/src/components/prompt-kit/`)
- `lucide-react`(아이콘), `use-stick-to-bottom`(자동 스크롤)
- **넣지 않는 것**: `shiki`(코드 강조, 무거움), AI SDK(`ai`), 외부 CDN 글꼴. 도구 인자 JSON은 기본 `<pre>`·`<details>`로 보이고, 키별 접기 뷰어(`react-json-view-lite`, MIT)는 필요해질 때 더한다

복사한 파일 머리에 원본 저장소·경로·커밋을 적고, `web/THIRD_PARTY_NOTICES.md`에 prompt-kit·shadcn·react-resizable-panels의 MIT, lucide의 ISC, Pretendard·JetBrains Mono의 OFL 고지를 둔다. 고지는 lock에 고정된 버전의 배포 파일에서 확인한다(전이 의존성까지 MIT라고 뭉뚱그리지 않는다). 복사한 파일은 동작에 필요한 만큼만 고치고, 고친 줄에는 이유를 적는다.

### 기존 화면과 함께 쓰기

- **CSS 층 순서**: `@layer legacy, theme, base, components, utilities;`를 첫 CSS 파일 맨 앞에 선언하고, 기존 `index.css`와 다른 화면 CSS를 실제로 `@layer legacy { … }`(또는 `@import … layer(legacy)`)로 감싼다. 선언만으로는 기존 CSS가 층에 들어가지 않는다. 층에 들지 않은 CSS는 층의 규칙을 이기므로, 기존 전역 규칙(`button`, `input`, `a` 등)이 새 컴포넌트를 덮지 않게 하기 위해서다. Tailwind는 `tailwindcss/theme.css`와 `tailwindcss/utilities.css`만 따로 가져온다(`@import "tailwindcss"`는 preflight까지 가져온다).
- **전역 초기화(preflight)**: Tailwind의 `preflight`는 가져오지 않는다. 같은 내용의 사본을 `.qa-root`와 포털 자리 아래로 범위를 좁혀 `base` 층에 둔다. `html`·`body`·`:host`·`::backdrop`·가상 요소 선택자는 앞에 이름만 붙여서는 같아지지 않으므로 하나씩 옮긴다. 모든 화면을 옮긴 뒤 원래 `preflight`로 바꾼다.
- **토큰**: shadcn 방식의 CSS 변수(`--background`, `--foreground`, `--primary`, `--muted`, `--border`, `--radius`, `--sidebar-*` 등)를 `:root`(라이트)와 `.dark`(다크)에 두고, Tailwind에는 `@theme inline { --color-background: var(--background); … }`으로 연결한다(`hsl()`로 다시 감싸지 않음, `--sidebar-background` 같은 옛 이름을 쓰지 않음). 기존 `index.css` 변수·클래스(`--primary`, `.dark`, `.border` 등)와 이름이 겹치면 기존 쪽 이름을 바꾼다.
- **다크 범위**: `.dark` 클래스와 `color-scheme`은 `<html>`이 아니라 질문 탭 뿌리(`.qa-root`)에 붙인다. `@custom-variant dark (&:where(.dark, .dark *))`. 저장된 선택이 없으면 라이트, "시스템"을 고른 경우에만 `matchMedia`를 따른다. 기본값을 다크에서 라이트로 바꿨다(2026-11-26 e2e: 다른 탭이 모두 밝아 질문 탭만 어두운 화면이 따로 놀았다).
- **포털**: Radix 포털(HoverCard·DropdownMenu·Tooltip·Sheet)은 기본이 `document.body`라 다크 범위·토큰·글꼴·범위 초기화를 벗어난다. `.qa-root` 안에 포털 자리를 두고 **모든 포털에 `container`를 넘긴다**(shadcn wrapper는 포털 인자를 노출하지 않으므로 `portalContainer` 인자를 더한다). 포털 자리의 조상에는 `overflow: hidden`·`transform`·`contain`을 주지 않고, 잘라야 하는 것은 안쪽 스크롤 칸에만 준다.
- **테마 (2026-11-21 선택)**: shadcn **Neutral**(MIT)의 라이트·다크 변수 값을 원본([`neutral.json`](https://github.com/shadcn-ui/ui/blob/main/apps/v4/public/r/colors/neutral.json)) 그대로 쓴다. 다크에도 `--radius: 0.625rem`을 둔다.
- **글꼴 (2026-11-21 선택)**: 본문은 **Pretendard Variable 전체 WOFF2**(OFL-1.1, 약 1.96MiB, 현대 한글 11,172자, `tnum`), 코드·JSON은 **JetBrains Mono Regular WOFF2**(OFL-1.1, 약 90KiB, 한글은 본문 글꼴로 대신)를 앱에 파일로 넣는다(`web/src/assets/fonts/`, 공식 배포 파일 그대로, 직접 서브셋을 만들지 않음 — OFL의 예약 글꼴 이름 규칙 때문). `@font-face`는 로컬 상대 경로, 굵기 범위 45~920, `font-display: swap`. 라이선스 파일을 함께 넣는다. 숫자 카운터·토큰·시간에는 `tabular-nums`, JSON에는 `font-variant-ligatures: none`.
- **아이콘 (2026-11-21 선택)**: `lucide-react`(ISC). 이름을 지정해 가져오고(`import { Mail } from 'lucide-react'`), 이름 사전·동적 불러오기를 쓰지 않는다.
- 후보 비교와 출처는 조사 보고서(커밋하지 않음, `.superpowers/qa-chat-ui-assets/report.md`)에 있고 결론만 여기에 적는다.
- **브라우저 하한**: Tailwind v4는 Edge·Chrome 111, Firefox 128, Safari 16.4 이상이다. 회사 PC 확인 목록에 넣는다.

## 실행 사건과 전달

### 사건

러너가 실행 중인 턴마다 메모리에 사건 목록을 둔다. 사건은 `{seq, t, type, ...}`이고 `seq`는 1부터 늘고 `t`는 턴 시작부터의 초다.

| `type` | 내용 | 내는 곳 |
|---|---|---|
| `stage` | `{node}`: prepare·compact·agent·tools·finalize·verify·compose | 러너의 노드 진행 콜백(지금의 `progress`) |
| `model_start` / `model_end` | `{stage, call}`. 끝에 `{status}` | `ObservedLlm.call`(메인과 서브 에이전트 모두) |
| `tool_start` | `{id, name, args, forced}`. `args`는 도구 인자(검색어·조건·메일 번호, 지금 `process.steps`의 `conditions`에 남는 것과 같은 수준) | `graph.tools`, `force_search` |
| `tool_end` | `{id, status, seconds, repeated, summary}`. `summary`는 숫자만(근거 수, 메일 수, 다시 검색 수, 빠진 항목 수) | 같은 곳, `Executor.steps`와 같은 값 |
| `draft_delta` | `{attempt, text}`: 초안 글 조각 | 게이트웨이 스트리밍([아래](#게이트웨이-스트리밍)) |
| `thinking_delta` | `{call, attempt, text}`: 메인 모델의 생각(추론) 글 조각. `call`은 같은 턴의 `model_start` 번호 | 게이트웨이 스트리밍([생각 흘리기](#생각-흘리기)) |
| `draft` | `{attempt, text, outcome}`: 초안 전체. `outcome`은 `accepted`·`unsourced`·`forced_search`·`coverage`·`invalid`·`final`. 되돌림 상세: `unsourced`면 `unsourced_count`(출처 번호 없는 문장 수), `coverage`면 `missing`(빠진 항목 이름 목록, 질문에서 나온 글) | `graph.response` |
| `verify` | `{kept, removed: [{text, reason}]}` | `check_evidence` 뒤 |
| `tokens` | `{input, cached_input, output}` | 모델 호출이 끝날 때 |
| `end` | `{status, error?}` | 턴이 끝날 때 |

- **도구 결과 원문은 사건에 넣지 않는다.** 메일 글은 지금처럼 상세 기록(켜져 있을 때만)에만 남는다. 사건에 들어가는 메일 유래 글은 초안·생각 글과 뺀 문장뿐이며(생각 글은 메일을 인용할 수 있어 초안과 똑같이 다룬다: `source_gone`이면 비운다), 이것은 지금도 답변·`process.removed`로 `mail.db`에 저장되는 것과 같은 종류다.
- **완전 삭제**: 되돌린 초안·실패한 턴의 초안도 남으므로, 턴이 근거 장부에 등록한 모든 메일을 `qa_turn_mail`에 저장해 그 메일을 완전 삭제하면 대화가 지워지게 한다. 저장 직전에 그 메일이 이미 지워졌으면 턴은 `source_gone`이고 사건의 메일 유래 글을 비운다([질문 탭 설계](agent-qa-design.md#완전-삭제-반영)).
- **저장**: 턴이 끝날 때(완료·중지·실패·시간 초과) 사건 목록과 `end`를 `qa_turn.process.events`로 함께 저장한다(새 열 없음, 실행 중 주기 저장 없음 — 쓰기 세 종류 원칙 유지). 서버가 실행 중에 꺼져 재시작 때 `interrupted`로 바뀐 턴은 DB에 남은 사건(보통 없음)에 `end(interrupted)`만 덧붙인다. 사건은 500개, 초안·생각 글은 턴 합계 200,000자까지다. 넘치면 오래된 `thinking_delta` → `draft_delta` → `model_start`/`model_end` → `tokens` → `stage` 순으로 버리고(`tool_*`, `draft`, `verify`, `end`는 남긴다), 그래도 초안 글이 넘치면 오래된 `draft`의 글을 뒤에서 자른다. 마지막 `draft`와 `end`는 버리지 않고, 버리거나 자르면 `truncated`를 표시한다. 다시 시도하면 비운다. 로그 파일에는 쓰지 않는다.
- 저장된 턴을 다시 열면 같은 과정 영역을 사건에서 다시 그린다. 사건이 없는 옛 턴은 지금의 `process.nodes`·`steps`로 줄을 만든다.

### SSE

- `GET /api/qa/turns/{id}/events?after={seq}`: `text/event-stream`. 연결하면 `after` 다음 사건부터 보내고, 새 사건을 기다려 보낸다(`id:`는 `seq`라 브라우저의 `Last-Event-ID`로 이어진다). 15초마다 주석 줄로 연결을 유지한다. `end`를 보내면 닫는다. 이미 끝난 턴이면 저장된 사건을 보내고 닫는다.
- 서버는 요청 스레드로 돈다. 동시에 열 수 있는 사건 연결은 4개이며, 넘치면 429를 주고 화면은 폴링으로 대신한다.
- 기존 Host·Origin 검사, 127.0.0.1 바인딩을 그대로 따른다. 같은 출처 GET이라 `EventSource`로 연다.
- **폴링 대신**: `GET /api/qa/turns/{id}?after={seq}`가 진행 정보와 함께 `events`(그 뒤 사건들)를 준다. 화면은 SSE가 열리지 않거나 끊기면 1초 폴링으로 바꾸고, 10초마다 SSE를 다시 시도한다.
- 질문 실행·사건 연결은 지금처럼 사용자 활동으로 센다.

### 게이트웨이 스트리밍

- 게이트웨이 `call`에 선택 인자 `on_delta(text)`를 더한다. 메인 단계(`qa_main`, 마무리 호출 포함)에서만 넘긴다. 서브 에이전트 출력은 JSON이라 흘리지 않는다.
- **연결별 지원**:
  - **OpenAI 호환, Claude API**: 스트리밍 응답을 받아 도구 인자 조각(`tool_calls[].function.arguments` 델타, `input_json_delta`)을 모은다. `submit_answer` 호출이면 인자 JSON을 받는 도중에 조금씩 해석해 `answer` 문자열의 새 글자만 `on_delta`로 넘긴다. 모은 결과는 지금과 같은 `LlmResult`로 돌려준다.
  - **로컬 Ollama(기본 연결)**: 2026-11-21 확인(`ollama 0.40.15`, `gemma4:e4b`, `stream: true`)에서 도구 호출은 생성이 끝난 뒤 한 조각으로 온다. 그래서 초안은 시도마다 한 번에 나타난다(`draft` 사건). 도구 호출 앞에 쓰는 일반 글(content)만 흘린다.
  - **codex·claude CLI 연결**: 스트리밍하지 않는다. 초안은 한 번에 나타난다.
  - **JSON 도구 방식**(`tool_mode: json`): 응답 글이 곧 JSON이라 OpenAI 호환·Ollama 모두 글 조각을 받아 같은 방법으로 `answer`를 꺼낸다.
- 스트리밍 중 오류·형식 오류·재시도 규칙은 지금과 같다. 재시도하면 같은 `attempt`의 조각을 버리고 다시 보낸다는 표시(`draft_delta`에 `reset: true`)를 보낸다.
- 토큰 수, 실행 기록(`ai_run`), 요청 한도(RPM)는 스트리밍과 상관없이 지금처럼 센다.

### 생각 흘리기

2026-11-30 사용자 요청: 메인 모델이 답을 찾아 가는 동안 생각(think) 글도 실시간으로 보이고, 접을 수 있게 한다.

- 게이트웨이 `call`에 선택 인자 `on_thinking(text)`를 더한다. `on_delta`처럼 메인 단계(`qa_main`)에서만 넘긴다. 서브 에이전트는 스트리밍하지 않으므로 생각도 흘리지 않는다.
- **연결별 생각 글의 위치**:
  - **로컬 Ollama**: 생각을 켠 경우(`thinking: true`, 또는 비워 두고 모델이 생각을 지원)에만 스트리밍으로 부르고 조각의 `reasoning_content`를 넘긴다. 이때도 초안 조각(`draft_delta`)은 흘리지 않는다(도구 호출이 끝에 한 조각으로 와서 이득이 없고, 기존 동작을 바꾸지 않음). 생각이 꺼져 있으면 지금처럼 스트리밍 없이 부른다.
  - **OpenAI 호환(사내 vLLM·SGLang·NVIDIA 등)**: 스트림 델타의 비표준 필드 `reasoning_content`(없으면 `reasoning`)를 꺼낸다. `ChatOpenAI`는 이 필드를 버리므로 조각 변환만 덮어쓴 하위 클래스를 쓴다. 생각 글을 다음 요청 이력에 다시 보내지 않는다.
  - **Claude API**: 응답의 `thinking` 블록 조각을 넘긴다.
  - **Gemini, codex·claude CLI**: 흘리지 않는다(스트리밍하지 않는 연결).
- 생각 조각은 아주 잘게(토큰 단위) 오므로 러너가 0.3초 또는 400자마다 묶어 한 사건으로 낸다. 초안 조각이나 호출 끝이 오면 남은 것을 먼저 낸다(순서 유지). 사건 500개 상한을 생각 글이 다 쓰지 않게 하기 위해서다.
- 다시 시도·재전송해도 앞 생각을 지우지 않는다(지우지 않는다는 과정 영역 원칙). 상세 기록·로그 파일에는 쓰지 않는다.
- **화면**: 과정 영역에서 그 호출의 첫 생각 조각 자리에 "생각" 블록 하나를 둔다(모델 호출마다 하나). 그 호출이 진행 중이면 "생각 중 · N자"로 펼치고 글이 늘면 블록 안에서 아래로 따라가며(높이 약 12줄, 넘치면 블록 안 스크롤), 호출이 끝나면 "생각 · N자"로 접는다. 사용자가 열거나 닫은 블록은 그 상태를 유지한다. 글은 글자 그대로 그린다.

## 서버 API 변경

| 요청 | 변경 |
|---|---|
| `GET /api/qa/turns/{id}/events?after=` | 새로 만듦(SSE) |
| `GET /api/qa/turns/{id}?after=` | `events`를 더함(폴링 대신) |
| `PATCH /api/qa/conversations/{id}` | 새로 만듦. `{title}` 1~100자, 앞뒤 공백 제거. `updated_at`은 바꾸지 않는다 |
| `GET /api/qa/conversations` | 그대로(`updated_at`으로 날짜 묶음) |

## PWA

- `web/public/manifest.webmanifest`(이름 "메일 매니저", `start_url: "/"`, `display: "standalone"`, 다크 배경색)와 아이콘(192·512px, 마스크 가능)을 넣고 `index.html`에서 연결한다. 서버의 정적 파일 응답이 `.webmanifest`를 `application/manifest+json`으로 주는지 확인한다.
- 서비스 워커는 넣지 않는다. 회사 전달 README에 Edge "앱으로 설치" 방법을 적는다.

## 보안

- 과정 영역의 모든 글(초안, 뺀 문장, 인자)은 글자 그대로 그린다. 확정 답변 렌더링 규칙은 바뀌지 않는다.
- 사건에는 도구 결과 원문을 넣지 않는다. 로그 파일에는 사건을 쓰지 않는다.
- 새 의존성은 `package-lock.json`으로 고정하고, 런타임에 외부로 나가는 요청(CDN 글꼴·아이콘)은 0건이어야 한다.
- 클립보드 복사는 사용자가 누를 때만 한다.

## 대안과 선택 이유

- **모델 토큰을 그대로 흘리고 확인 뒤 지우기**: 일반적인 채팅 UI 방식이지만 사용자가 "지우지 않고 과정으로 보이기"를 골랐다. 확정 답변에는 확인된 단위만 남는다는 수용 기준을 지키면서 실시간성을 얻는다.
- **답을 도구 인자가 아니라 일반 글로 쓰게 메인 프로토콜 바꾸기**: 로컬 Ollama에서도 초안을 글자 단위로 흘릴 수 있지만, 제출 관문과 측정 결과(P3 개선 판정 정확 86.7)를 다시 재야 한다. 이번 범위 밖이다.
- **assistant-ui 런타임**: 완성도는 높지만 우리 턴·사건 모델을 그 메시지 모델로 바꿔 넣는 층이 생기고 1.0 전 API 변화가 잦다.
- **질문 탭에만 갇힌 Tailwind**: 전체 스타일 교체가 예정돼 있어 앱 전체 기반으로 설치한다.
- **1초 폴링만 유지**: 초안 조각을 흘리기 어렵고 사건이 몰릴 때 늦다. 대신 연결이 막히면 폴링으로 돌아간다.

## 검증 기준

- 실행 중 도구 호출 줄이 그 도구가 시작될 때 생기고 끝날 때 결과 요약·시간으로 바뀐다(SSE에서 1초 이내, 폴링에서 2초 이내).
- 제출 관문에서 되돌려진 초안과 되돌림 사유, 근거 확인에서 뺀 문장이 과정 영역에 남고, 새로 고친 뒤에도 같은 순서로 보인다.
- 확정 답변에는 근거 확인을 통과한 단위만 있다. 근거 확인이 실패하면 확정 답변이 없고 턴이 실패로 보인다(과정의 초안은 "근거 확인 전"으로 남는다).
- OpenAI 호환 연결(시험용 가짜 서버)에서 초안이 여러 조각으로 나뉘어 도착하고, 이어 붙인 글이 최종 `submit_answer`의 `answer`와 같다. Ollama 연결에서는 한 번에 도착한다.
- 생각을 켠 메인 모델(Ollama `reasoning_content`, OpenAI 호환 `reasoning_content`, Claude `thinking`)의 생각 글이 여러 조각으로 도착해 "생각" 블록에 쌓이고, 그 호출이 끝나면 블록이 접히며 다시 펼칠 수 있다. 생각이 꺼진 Ollama는 지금처럼 스트리밍하지 않는다.
- SSE 연결을 끊으면 폴링으로 바뀌고 빠진 사건 없이 이어진다. 연결 5개째는 429이고 화면은 폴링으로 동작한다.
- 한글 조합 중 Enter로 질문이 보내지지 않는다. Shift+Enter는 줄바꿈이다.
- 위로 올려 읽는 중에는 새 사건이 와도 스크롤이 움직이지 않고 "아래로" 버튼이 보인다.
- 다크·라이트 전환이 질문 탭과 그 안의 포털(메뉴, 미리보기 카드, 서랍)에 함께 적용되고, 다른 화면의 모양은 바뀌지 않는다(기존 화면 브라우저 시험 통과).
- 질문 탭 화면에서 외부로 나가는 요청이 0건이다.
- 이름 바꾸기·삭제·새 대화·복사·중지·다시 시도가 동작하고, 900px 미만에서 서랍으로 같은 기능을 쓸 수 있다.
- Edge에서 "앱으로 설치"가 보이고, 설치한 창에서 질문 탭이 동작한다.
