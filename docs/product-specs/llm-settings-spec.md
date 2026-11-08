---
type: Specification
title: LLM 연결과 단계별 설정
description: 로컬·사내·외부 LLM 연결과 단계별 모델·effort·프롬프트 설정, 데이터 경계
status: accepted
phase: P0 (기본 연결), P2 (설정 탭)
last_updated: 2026-11-08
---

# LLM 연결과 단계별 설정

LLM을 어디에 연결하고 단계마다 어떤 모델을 쓸지 사용자가 바꿀 수 있게 하는 기능이다. 데이터 경계는 [ADR-0001](../design-docs/adr/0001-local-first-single-user.md)을 따른다.

## 요구사항

- OpenAI 호환 방식과 Claude(Anthropic Messages) 방식 endpoint를 모두 지원한다. endpoint를 등록할 때 연결 시험을 한다.
- API 키 없이 Codex CLI 로그인으로 쓰는 `codex exec` 경로도 지원한다. 외부 API이므로 회사 메일은 보내지 않는다.
- 단계(예: 등재 판정, 이미지 설명, 질의 변환, 요약·위키 갱신, 추출, 답변 생성, 초안 작성)마다 endpoint, 모델, effort, 시스템 프롬프트를 설정 탭에서 바꿀 수 있다.
- 페르소나도 설정 탭에서 관리한다([회신 필요와 초안](reply-draft-spec.md)).
- 회사 메일은 로컬 모델과 사내 endpoint로만 보낸다. 공용 외부 API는 provider별 허용 데이터 등급으로 차단한다.
- 임베딩은 endpoint와 관계없이 항상 로컬 모델로 만든다.
- endpoint API 키는 평문 설정 파일이나 메일 저장소에 저장하지 않는다.

## 수용 기준

- 단계별 모델을 바꾸면 다음 실행부터 바뀐 모델이 쓰인다.
- 허용 데이터 등급상 회사 메일을 받을 수 없는 provider로는 메일 내용이 담긴 요청이 나가지 않고, 차단 기록이 남는다.
- OpenAI 호환 endpoint, Claude 방식 endpoint, `codex exec` 경로 각각으로 연결 시험이 통과한다.
- 프로젝트 자동 테스트는 로컬 모델(Ollama)만 쓴다. 외부 API와 `codex exec`는 사람이 돌리는 연결 시험에만 쓴다.
