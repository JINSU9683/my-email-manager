---
type: Execution Plan
title: Outlook 사진을 기준으로 메일 목록 통일
description: 공통 3줄 메일 행과 선택·첨부·날짜 표시를 목록 화면에 적용하고 브라우저로 검증
status: completed
---

# Outlook 사진을 기준으로 메일 목록 통일

**목표:** 사용자 사진의 보낸 사람 / 제목·날짜 / 미리보기 순서와 얇은 구분선·회색 선택 행을 기존 목록에 적용한다.

**설계:** [공통 메일 목록 행](../design-docs/mail-viewer-design.md#공통-메일-목록-행). React·TypeScript·기존 CSS를 쓰며 새 제품 의존성과 API 변경은 없다. 사용자의 직접 구현 요청에 따라 현재 작업 브랜치에서 직접 진행한다.

## 작업

- [x] 기존 메일함 브라우저 시험에 보낸 사람→제목→미리보기의 세로 순서와 날짜·첨부가 가려지지 않는 검증을 더하고 실패를 확인한다.
- [x] `web/src/mail-list.tsx`의 공통 `MailListContent`를 만들고 메일함·검색 결과·뷰어 관련 메일·판단함·제외함의 메일 정보에 적용한다. 기존 선택·정렬·강조·스레드 펼치기·관리 버튼을 유지한다.
- [x] 관련 브라우저 시험과 전체 pytest, ruff check·format, lint-imports, mypy, web lint·typecheck·build를 실행한다. 합성 메일 화면을 실제 브라우저에서 비교하고 변경 diff를 확인한다.

## 검토 초점

- 긴 보낸 사람·제목·미리보기가 날짜와 클립을 가리거나 목록 너비를 늘리지 않는가.
- 날짜 없는 검색 결과와 인용 복원 메일을 열 수 있는가.
- 검색 강조와 맞은 첨부 이름, 기록 전용·복원 표시가 남아 있는가.
- 키보드 선택과 스레드 펼치기·제외함 복원이 유지되는가.
- 첨부·회신 상태를 제목에서 임의로 만들어내지 않는가.

## 검증 결과

- 실패 확인: 기존 메일함에서 보낸 사람과 제목의 y좌표가 같아 세 줄 순서 검증이 실패했다. 구현 뒤 같은 시험과 기존 선택·키보드·무한 스크롤·스레드 펼치기가 통과했다.
- `uv run pytest`: 1107 passed, 88 skipped (288.21초).
- `MAILMGR_TEST_BROWSER=1 uv run --with playwright pytest tests/features/viewer/test_mailbox_browser.py tests/features/viewer/test_browser.py tests/features/search/test_browser.py -rs`: 14 passed, 1 skipped (25.09초). 건너뛴 시험은 샘플 PST가 필요한 실제 메일 20통 비교다. Playwright는 임시 실행 환경에서만 추가했고 lock과 제품 의존성은 바꾸지 않았다.
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`: 모두 통과(289개 형식 확인, import 계약 3개 유지, 160개 소스 타입 오류 없음).
- `web`의 `npm run lint`, `npm run typecheck`, `npm run build`: 통과.
- 합성 메일로 실제 빌드를 Chrome에서 확인했다. 기본 행은 구분선 포함 77px, 선택 배경은 `rgb(225, 225, 225)`다. 390px 화면에서 목록과 페이지의 가로 넘침이 없고 제목이 날짜와 겹치지 않는 것을 확인했다.
- `git diff --check`와 변경 범위·시크릿 검토를 마쳤다. 실제 Outlook·LLM·임베딩·작업 스케줄러 옵트인 시험은 실행하지 않았다. 회신 상태는 앱에 자료가 없어 사진의 보라색 회신 표시는 추정해 넣지 않았다.
