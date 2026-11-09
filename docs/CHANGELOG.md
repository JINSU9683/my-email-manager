---
type: Changelog
title: 릴리스 이력
description: 프로젝트의 버전별 주요 변경 사항
status: stable
---

# CHANGELOG

이 프로젝트의 주요 릴리스 변경을 기록한다.
[Semantic Versioning](https://semver.org/lang/ko/)을 따른다.

## [Unreleased]

### Added
- 요구사항 명세(개요와 기능별 명세 15개), 용어집, ADR 0001~0009, 기술 스택 설계 문서와 P0 설계 문서.
- 참고 자료(PST·Outlook, 메일 본문 처리, 한국어 검색, LLM·에이전트, 웹앱 실행 환경), 보안 위협 모델, P0 실행 계획, 회사 PC 설치 시험 절차.
- 프로젝트 골격: uv·Python 3.12 패키지, 127.0.0.1 전용 로컬 웹 서버, React 화면, 검사 도구(ruff·mypy·import-linter·pytest).
- 공용 핵심: SQLite 메일 저장소와 해시 원본 보관소, 이어 할 수 있는 작업 실행기, 실행 잠금, 이벤트, LLM 게이트웨이(데이터 등급 차단, Windows 자격 증명 관리자 키), GPU 임대.
- 수집과 정규화: PST 직접 읽기와 Outlook COM 증분·전체 목록 수집, 사본 통합(이동·사라짐), 스레드, 인용 분리, 표·서명 정리, 메일 Markdown.
- 등재 판정(규칙·스레드 상속·로컬 LLM), 판단 요청(판단함·제외함), 아침 알림.
- 첨부 텍스트 추출, 장식 이미지 판별, 로컬 비전 모델의 이미지 텍스트화, 첨부·메일 해석(계층별 메일 문서).
- 검색 색인: KURE-v3 벡터와 Kiwi 키워드 색인(원문 사본 없음, 첨부 상한).
- 초기 구축 마법사와 메일 원천 관리(PST 추가·등록 해제, 진행률·일시정지·이어하기·실패 재시도, 색인 다시 만들기).
- 정기 실행: Windows 작업 스케줄러(1시간·02:00·아침 알림)와 `mailmgr run hourly|nightly|sync`, 지금 동기화, Outlook 대체 PST.
- Outlook 범주 기록, 캐시 모드 오프라인 기간 밖 메일 구분(`outside_offline_window`).
- 합성 메일 5만 통 성능 시험(`MAILMGR_TEST_SCALE=1`)과 병목 수정: 검색 훑기를 형태소 분석 전 입력 요약값으로 거름, 정규화·Markdown·등재 판정·첨부의 반복 전체 조회 제거.

## [0.1.0] - 2026-11-08

### Added
- OKF 기반 문서 하네스 초기 구성.
