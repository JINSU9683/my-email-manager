---
type: Execution Plan
title: "P3 개선 4차(근거 찾기 개선) 실행 계획"
description: 근거 찾기(semantic_search) 서브 에이전트만 따로 재는 벤치마크를 만들고 기준선을 잡은 뒤, 검색·관련도 채점·근거 문장 고르기 중 약한 단계를 고치는 단계의 체크리스트
status: in_progress
last_updated: 2026-11-23
---

# P3 개선 4차(근거 찾기 개선) 실행 계획

> **실행 방식**: 3차와 같다. 측정은 네모트론 키 9칸(`--endpoints "nvidia*"`), 자료 `pst_sample/reports/p3b2/data-nemo-img`, 설정 `pst_sample/reports/p3c/config-nemo-img`(답변·채점 네모트론), 측정 하나씩. 브랜치 `p3d-evidence`.

**목표**: 근거 찾기의 약한 단계를 숫자로 찾고 고친다(2026-11-23 사용자 결정 "Semantic search 수정", 추천대로 벤치마크부터).

**왜**: 메인 질문 흐름 비교(3차)에서 근거 찾기는 정답 메일을 77% 턴에서 잡았고, 틀린 턴 대부분은 정답 메일을 이미 잡았다. 그러나 검색 후보와 채점 결과가 기록되지 않아 어느 단계가 약한지 알 수 없다.

## E0. 근거 찾기 벤치마크

설계는 [`agent-qa-design.md`](../design-docs/agent-qa-design.md)의 "근거 찾기 벤치마크".

- [ ] `find_evidence` 동작 이력(`history=True`), `qa bench-evidence`(조건 재현 `--conditions-from`, 읽기·탐색 넘기기 기록만/`--with-explore`, 단계 지표·실패 분류·집계, `--rejudge`), 시험.
- [ ] 기준선: 103문항 × 3회, 조건은 메인 질문 흐름 비교 보고서(`qa-dev-dci-img`·`qa-test-dci-img`)에서 재현.
- [ ] 실패 진단과 개선 후보를 사용자와 고른다.
