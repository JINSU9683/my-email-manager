---
type: Execution Plan
title: 답의 내부 표기를 메일 뷰어 링크로
description: 모델이 답에 옮겨 쓴 mail:번호를 메일 뷰어 링크로 바꾸고, 짝짓기 토큰에서 내부 표기를 뺀다
status: in_progress
last_updated: 2026-12-05
---

# 답의 내부 표기를 메일 뷰어 링크로

2026-12-05 사용자 결정 "뷰어 링크로 바꾸기". 규칙과 근거는 [질문 탭 설계의 조립 7번](../design-docs/agent-qa-design.md#조립)에 둔다.

- [x] 설계 문서에 조립 규칙과 짝짓기 토큰 규칙을 적는다.
- [x] 실패 시험을 먼저 쓴다: 장부에 있는 메일의 `mail:번호`(백틱·괄호·여러 번호 포함)는 `[메일 열기](/mail/번호)`, 장부에 없는 번호와 `thread:번호`는 지움, 답 단위 글도 같게 바뀜, 짝짓기 토큰에서 내부 표기·링크 경로를 뺌, 화면은 `/mail/번호`만 새 창 링크로 살림.
- [x] `domain/answer.py` 조립·답 단위, `domain/attribution.py` 토큰, `web/src/markdown.tsx` 링크를 고친다.
- [x] 아키텍처와 개요서를 맞추고 시험·검사·빌드를 돌린다.
- [ ] 개발 세트 3회(`attr4-new`와 같은 조건)로 측정해 비교한다.
