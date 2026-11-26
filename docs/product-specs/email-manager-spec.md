---
type: Specification
title: 이메일 매니저 개요 명세
description: 제품 목적, 사용자·운영 환경, 단계별 범위와 기능별 명세 지도
status: accepted
last_updated: 2026-11-14
---

# 이메일 매니저 개요 명세

용어는 [용어집](../GLOSSARY.md), 되돌리기 어려운 결정은 [ADR](../design-docs/adr/index.md), 기술 선택은 [기술 스택](../design-docs/tech-stack-design.md)을 따른다. 기능별 상세 요구사항과 수용 기준은 아래 기능별 명세에 있다.

## 목적

Outlook 메일을 읽어 와 RAG와 LLM 위키로 질문에 답하고, 스레드·토픽을 요약하며, 회신 초안을 준비하는 1인용 이메일 매니저.

## 사용자와 운영 환경

- 사용자 1명이 자기 PC에서 실행하는 로컬 웹앱이다([ADR-0001](../design-docs/adr/0001-local-first-single-user.md), [ADR-0007](../design-docs/adr/0007-local-web-app.md)).
- 운영: 회사 PC(Windows, RTX A4000 16GB, 기존(Classic) Outlook 캐시 모드(오프라인 유지 3개월), Exchange Online(`outlook.office365.com`), 관리자 권한과 모델 다운로드 가능, 밤에도 켜 둠).
- 개발: 개인 PC(RTX 3070 Ti 8GB). 실제 회사 메일은 개발 PC로 가져오지 않는다.
- 메일 규모: 현재 5,000통 이하이며, 저장소 교체 없이 5만 통까지 감당한다. 짧은 본문과 불필요한 메일이 많고, 본문 삽입 이미지가 많다. HWP 첨부는 없다.

## 공통 원칙

- 데이터는 원본·정규화·AI·위키 4계층과 사용자 입력으로 나눈다([ADR-0002](../design-docs/adr/0002-four-layer-data.md)).
- 실행 중인 Outlook에 영향을 주지 않는다([ADR-0004](../design-docs/adr/0004-outlook-access-and-ingestion.md)).
- 기능 모듈은 서로 직접 의존하지 않는다([ADR-0005](../design-docs/adr/0005-modular-monolith.md)).
- 화면 최상단에 서버 상태를 한 줄로 보인다. 우선순위는 서버 연결 끊김 > 서버 오류 발생 > 검색 준비 중 > 사용 중·가져오기 일시중지(N분 뒤 재개, 지금 재개) > 가져오기 실행 중(단계·진행 수) > 정상 대기다. 5초마다 확인하고(빌드가 시작되면 바로 새로 고침), 누르면 메일 원천의 가져오기 진행 표로 간다(설정 파일 오류는 설정으로). 서버를 끄면 5초 안에 "서버 연결 끊김"이 된다(2026-11-11 사용자 요청).
- "서버 오류 발생"은 지금의 상태만 뜻한다: 30분 안에 난 예기치 못한 서버 오류(요청·가져오기 작업·가져오기 스레드 예외)이거나, 마지막으로 끝난 가져오기가 실패한 경우다. 메일 한 통 처리 실패는 격리·기록·재시도되는 정상 경로라 배지를 바꾸지 않고, 설정의 가져오기 표 "최근 오류"에 시각·단계와 함께 보인다(실패 문구는 메일 내용을 담을 수 있어 보이지 않는다). 지난 실패 뒤 성공한 가져오기가 있으면 배지는 정상으로 돌아온다(2026-11-12 회사 PC 피드백: 가져오기가 시작되면 배지가 "서버 오류 발생"으로 바뀌어 서버를 다시 켤 때까지 남았다).
- 서버 로그는 `<data>/logs/server.log`에 날짜별로 남기고 14일 지난 파일은 지운다.

## 단계와 기능별 명세

| 단계 | 기능별 명세 |
|---|---|
| P0 수집 기반 | [초기 구축과 PST 추가](initial-build-spec.md), [메일 수집과 정규화](ingestion-spec.md), [등재 판정](triage-spec.md), [판단 요청](decision-request-spec.md), [첨부와 이미지 텍스트화](attachment-spec.md), [LLM 연결과 단계별 설정](llm-settings-spec.md)(기본 연결) |
| P1 검색 | [검색](search-spec.md), [메일 뷰어](mail-viewer-spec.md) |
| P2 에이전트 질의응답 | [질문 탭(에이전트)](agent-qa-spec.md), [사용자 프로필](user-profile-spec.md), [LLM 연결과 단계별 설정](llm-settings-spec.md)(설정 탭) |
| P3 업무 보조 | [LLM 위키와 스레드 요약](wiki-spec.md), [토픽과 토픽 다이제스트](topic-spec.md), [회신 필요와 초안](reply-draft-spec.md), [액션 아이템](action-item-spec.md) |
| P4 지식층 | [장기 메모리와 시간·상태](memory-spec.md), [인물과 연관 관계](people-relations-spec.md) |

P2의 에이전트는 정규화층의 메일별 Markdown을 탐색하고, P3에서 위키층이 생기면 위키 탐색을 더한다.

## 미정 사항

- EWS 사용 가능 여부(사용자 확인 예정). 가능하면 수집 어댑터로 추가를 검토한다.
