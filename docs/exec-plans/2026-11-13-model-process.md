---
type: Execution Plan
title: 로컬 모델을 별도 모델 프로세스로
description: 임베딩·토큰 세기·Kiwi·리랭커를 서버 밖 모델 프로세스로 옮겨 모델 불러오기 순간의 응답 지연을 없앤다
status: in-progress
---

# 로컬 모델을 별도 모델 프로세스로

2026-11-13 사용자 결정: 스트레스 시험에서 남은 지연(모델 불러오기 순간의 GIL 멈춤)을 프로세스 분리로 근본 해결한다. 에이전트(P2)가 검색 도구를 자주 부를 것과 회사 PC가 LLM을 사내 API로 쓰는 점을 함께 고려했다.
결정은 [ADR-0011](../design-docs/adr/0011-model-process.md), 방식은 [모델 프로세스 설계](../design-docs/model-process-design.md), 배경 측정은 [적재 중 멈춤·요청 응답 시간 개선](2026-11-13-build-responsiveness.md)의 3차 재시험이다.

## 작업

1. 모델 프로세스 본체: 시작·예열·두 차선 실행·내리기·종료, 로그(`logs/model.log`)
2. 서버 쪽 연결: 파이프 요청 짝짓기, 상태 확인, 죽었을 때 다시 띄우기(5분 세 번 제한), Windows 작업 개체
3. 어댑터: `Embedding`·`Reranker`·`Tokenizer` 포트를 모델 프로세스 요청으로 구현, 토큰 수·Kiwi 캐시와 묶음 요청
4. 조립 변경: `SearchRuntime`·`assembly`·`mailmgr run`이 모델 프로세스를 쓰고, `GpuMonitor`가 두 PID를 셈
5. 준비 전 검색: 2초 기다린 뒤 키워드 결과만, 알림 문구(화면 포함)
6. 함께 할 작은 개선: 검색용 CPU 사본 float32, 상태 확인(`/health`)이 요청마다 DB 연결·설정 파일을 새로 열지 않게
7. 회귀 시험(설계 "시험"), 스트레스 전 시나리오 재실행, 브라우저 확인

## 진행

- 작업 1~6 완료(Codex 작업자 E·F), 2026-11-13 작업 G에서 GPU 내리기 뒤 메모리 미반환(참조 순환)과 재시작 중 검색 대기 겹침을 고쳤다.
- 작업 7: pytest·실제 모델 시험·스트레스 전 시나리오 통과(6차, 결과는 [적재 중 멈춤·요청 응답 시간 개선](2026-11-13-build-responsiveness.md)). 브라우저 확인이 남았다.

## 검증

- pytest(가짜 백엔드 자식 프로세스 시험 포함), `MAILMGR_TEST_EMBED=1` 실제 모델 같음 확인, lint·format·import 규칙·mypy·화면 lint/typecheck/build
- 서버 프로세스에 torch·transformers·sentence-transformers·kiwipiepy가 import되지 않음
- `scripts/stress_build.py` 전 시나리오(기준 실행 처리 시간 10% 넘게 늘지 않음 포함)
