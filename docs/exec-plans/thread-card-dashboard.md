---
type: Execution Plan
title: 스레드 카드 대시보드 구현
description: 보드와 목록, 즐겨찾기, 카드 정렬 및 회귀 검증
status: completed
---

# 스레드 카드 대시보드 구현

사용자가 최근에 바뀐 스레드를 훑고 직접 즐겨찾기한 스레드에 돌아올 수 있게 한다. 두 보기는 서버가 정렬한 같은 카드 목록과 기존 상세를 사용한다. React·Tailwind·SQLite의 기존 의존성을 쓴다. [스레드 카드 명세](../product-specs/mail-viewer-spec.md#스레드-카드-탭) · [대시보드 설계](../design-docs/mail-viewer-design.md#대시보드)

- [x] `test_cards.py`에서 즐겨찾기 저장·해제, 복수 페이지 정렬과 필터를 시험하고 실패를 확인한다. `app/schema.py`, `app/cards.py`, `app/viewer_api.py`, `features/viewer/cards.py`와 `features/interpretation/card_read.py`에서 저장과 커서를 연결한다.
- [x] `test_cards_browser.py`에서 두 보기 전환, 새로고침, 별 버튼, 패널 닫기 및 기존 목록 동작을 시험한다. `web/src/cards.tsx`에서 공유된 검색·정렬과 보기별 레이아웃을 연결한다.
- [x] 실제 코드와 `ARCHITECTURE.md`, HTML 개요서를 맞춘다.
- [x] 백엔드, 프런트엔드 빌드와 브라우저 시험, `graphify update .`, `git diff`를 확인한다.

별을 연달아 눌러도 같은 즐겨찾기가 중복 저장되지 않아야 한다. 미결과 최근 시각이 같은 카드의 페이지 경계에서 빠짐이나 중복이 없어야 한다. 기존 상세 주소와 근거 열기, 좁은 화면 목록 동작을 회귀 시험으로 확인한다.

`uv run pytest -n 4`에서 2,164개 통과, 옵트인 등 121개 건너뜀. 질문 탭과 스레드 카드의 Playwright 시험 30개, 화면 lint·typecheck·build, Python lint·format·import·type 검사도 통과했다. 합성 메일 5만 통으로 직렬 측정한 응답 시간은 첫 페이지 0.30초, 거르기 0.03초, 다음 페이지 0.30초였다.
