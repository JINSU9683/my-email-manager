---
type: Execution Plan
title: 검색 색인과 메일 Markdown 처리량 측정
description: 샘플 사본 프로파일, 결과 동일성을 유지하는 개선 검토 및 검증
status: completed
---

# 검색 색인과 메일 Markdown 처리량 측정

- [x] 지침·담당 설계 확인 및 측정 기준 기록
- [x] 사본 PST로 동일 입력 준비, cProfile·GPU 메모리·모델 적재 분리 측정
- [x] 효과가 확인된 후보만 적용하고 FTS·벡터·Markdown 동일성 확인
- [x] 실제 검색 수용 시험과 전체 검증 실행
- [x] 설계 측정 기록 정리, diff·시크릿 확인 및 커밋

기록과 결정은 [검색 색인 설계](../design-docs/search-index-design.md#실측과-채택-판단-2026-11-10)와 [메일 Markdown 설계](../design-docs/mail-markdown-design.md#처리량-실측-2026-11-10)에 둔다. 묶음 32는 벡터 동일성 기준 미달, Kiwi 캐시는 효과 10% 미만으로 채택하지 않았다. Markdown 재읽기 생략만 제품에 적용했다.

## 검증

- `uv run pytest`: 463 passed, 19 skipped, 240.06초.

- 실제 샘플 검색 수용 시험: 1 passed, 175.00초, Recall@10 0.9791666667 / MRR 0.8053627796.
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`, `uv run mypy`: 모두 통과(192개 파일 포맷, import 계약 3개, mypy 소스 116개).
- 웹 수정 없음. 실제 Outlook·COM·외부 API·스케줄러 시험은 실행하지 않았다.
