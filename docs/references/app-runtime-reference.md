---
type: Reference
title: 웹앱과 실행 환경
description: FastAPI·pywebview 웹앱, 답변 Markdown 렌더링, 스케줄링, 의존성 관리
last_verified: 2026-11-16
---

# 웹앱과 실행 환경

웹 UI와 실행 환경에 쓰는 외부 자원이다. 앱 형태는 [ADR-0007](../design-docs/adr/0007-local-web-app.md)에 있다. 버전·날짜는 2026-11-08 조사 기준이다.

| 이름 | 역할 | 라이선스 | 링크 |
|---|---|---|---|
| FastAPI | 127.0.0.1 로컬 API 서버 | MIT | [PyPI](https://pypi.org/project/fastapi/) |
| React + TypeScript | 브라우저 UI | MIT | |
| react-markdown 10.x (잠금 10.1.0) | 질문 탭 답변 Markdown 렌더링. P2에서 도입 | MIT | [npm](https://www.npmjs.com/package/react-markdown), [GitHub](https://github.com/remarkjs/react-markdown) |
| remark-gfm 4.x (잠금 4.0.1) | 답변의 표·목록 등 GFM 문법 | MIT | [npm](https://www.npmjs.com/package/remark-gfm) |
| pywebview | 필요 시 데스크톱 창으로 감싸기 | BSD-3 | [PyPI](https://pypi.org/project/pywebview/) |
| APScheduler 3.x | 앱 실행 중 주기 작업 | MIT | [PyPI](https://pypi.org/project/APScheduler/), [릴리스](https://github.com/agronholm/apscheduler/releases) |
| Windows 작업 스케줄러 | 앱이 꺼져 있어도 도는 1시간 주기·02:00 작업 | OS 내장 | [문서](https://learn.microsoft.com/en-us/windows/win32/taskschd/task-scheduler-start-page) |
| uv | Python 3.12 환경과 해시 고정 lock | MIT / Apache-2.0 | [문서](https://docs.astral.sh/uv/) |

- APScheduler 4.x는 2025-04 이후 알파에 머물러 있어 3.x를 쓴다.
- 작업 스케줄러 작업은 사용자 계정으로 "로그온한 경우에만 실행"으로 등록해 관리자 권한과 암호 저장을 피한다. 놓친 실행은 `StartWhenAvailable`로 보충한다.
- 답변 Markdown은 모델이 만든 믿지 않는 글이다. `web/src/markdown.tsx`는 `skipHtml`로 HTML을 그리지 않고, `allowedElements`로 허용 요소만 그리며(나머지는 `unwrapDisallowed`로 글만 남김), `urlTransform`으로 출처 링크(`#cite-…`)와 앱 이미지 주소 외의 링크·이미지 주소를 지운다. 외부 요청 0건을 브라우저 시험으로 확인한다([질문 탭 설계](../design-docs/agent-qa-design.md#화면)).
- Windows 서비스(pywin32 서비스, NSSM, WinSW)는 관리자 권한이 필요하고 사용자 세션의 Outlook에 접근하기 어려워 쓰지 않는다.
