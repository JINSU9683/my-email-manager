---
type: Execution Plan
title: "P0 수집 기반 실행 계획"
description: 메일 수집·정규화·등재 판정·첨부 텍스트화·초기 구축 UI를 만드는 P0 단계의 체크리스트
status: completed
last_updated: 2026-11-16
---

# P0 수집 기반 실행 계획

P0 범위는 [개요 명세](../product-specs/email-manager-spec.md)의 P0 행에 있는 기능별 명세다. 위험한 미확인 사항을 먼저 PoC로 확인하고, 설계 문서를 확정한 뒤(docs-first) 구현한다. 개발은 개인 PC에서 합성·개인 샘플 메일로 하고, 회사 PC 시험은 마지막 단계에서 한다.

> **상태(2026-11-16)**: 개발 PC에서 할 작업은 모두 끝났다. 남은 체크박스 중 회사 PC 항목은 [회사 PC 설치 시험](2026-11-09-company-pc-install-test.md)과 [회사 PC 필수 확인](2026-11-11-company-pc-check.md)에서, 판단 응답의 장기 메모리 반영은 P4에서 다룬다.

## 0. 준비와 PoC

- [x] 개발용 샘플 PST 준비: `pst_sample/test_mailbox.pst`(약 37MB, Git 추적 제외. 지금은 `pst_sample/legacy/`로 옮기고 ground truth가 있는 [배포본 2026-11-08_v1.0.0](../references/pst-outlook-reference.md#샘플-배포본-2026-11-08_v100)을 쓴다). 한국어 Outlook 인용 머리글, 본문 삽입 이미지, 압축 RTF 본문, 첨부 메일, 사본이 들어 있는지는 PoC-1에서 확인한다.
- [x] PoC-1 pypff: SearchKey, Internet-Message-ID, Conversation Index, HTML·압축 RTF 본문, 임베디드 msg를 꺼낼 수 있는지 ([결과](../references/pst-outlook-reference.md#poc-1-결과-2026-11-08-샘플-pst)). 임베디드 msg와 `ks_c_5601-1987` 문자셋은 샘플에 없어 미검증으로 남긴다.
- [x] PoC-2 식별자: 폴더 이동 시 NID 유지 여부, 읽음 표시 변경 시 수정 시각 갱신 여부 ([결과](../references/pst-outlook-reference.md#poc-2-결과-2026-11-08-샘플-pst-복사본)). 이동하면 NID가 바뀌고, 이동·읽음 변경은 수정 시각을 바꾸지 않는다. Exchange 메일함은 회사 PC에서 다시 확인한다.
- [x] PoC-3 Outlook COM: `GetTable` 증분 조회, `.msg` 저장, 창 없는 기동과 종료, 보안 경고 여부 ([결과](../references/pst-outlook-reference.md#poc-3-결과-2026-11-08-샘플-pst-복사본)). 증분 필터는 DASL에 UTC 시각을 쓴다. 보안 경고는 회사 PC에서 다시 확인한다.
- [x] PoC-4 KURE-v3: Windows에서 `sdpa`와 1024차원 축소로 로드, 3070 Ti에서 속도·VRAM 측정 ([결과](../references/korean-retrieval-reference.md#poc-4-결과-2026-11-08-rtx-3070-ti-8gb)). 카드 점수 재현, 최대 4,096토큰에서 8.5통/초·5.5GiB.
- [x] PoC-5 SQLite: Python 3.12에서 sqlite-vec 확장 로드, FTS5에 Kiwi 토큰 색인, 한 트랜잭션 쓰기 ([결과](../references/korean-retrieval-reference.md#poc-5-결과-2026-11-08)). 실패 시 4개 테이블 모두 되돌려짐, Kiwi 색인 재현율 0.971.
- [x] PoC-6 이미지: Ollama 비전 모델과 PaddleOCR로 한국어 스크린샷 텍스트화 품질 비교 ([결과](../references/mail-content-reference.md#poc-6-결과-2026-11-08-rtx-3070-ti)). 기본은 `qwen3-vl:8b-instruct`. `gemma4:e4b`는 Ollama 0.40.15에서 빠르지만 지시문에 민감하다.
- [x] PoC 결과를 참고 자료 문서에 반영한다(각 문서의 "PoC-N 결과" 절).

## 1. 설계 문서 (구현 전 확정)

2026-11-08 사용자 검토를 거쳐 확정(`accepted`)했다.

- [x] `design-docs/data-model-design.md`: 4계층과 사용자 입력의 저장 구조(메일, 사본, 스레드, 인용 블록, 첨부, AI 산출물의 모델·프롬프트·버전 기록, 작업 체크포인트)
- [x] `design-docs/ingestion-design.md`: 수집 포트와 COM·PST 어댑터, 증분·이어하기·사본 통합 절차, 스레드 복원과 인용 분리 규칙
- [x] `design-docs/mail-markdown-design.md`: 메일별 OKF Markdown 형식과 탐색용 index.md 구조
- [x] `design-docs/module-structure-design.md`: 패키지 구조, 공용 핵심의 포트·이벤트 목록, import 규칙 계약([ADR-0005](../design-docs/adr/0005-modular-monolith.md))

## 2. 프로젝트 골격

- [x] uv 프로젝트(Python 3.12), 해시 고정 lock, ruff·타입 검사·pytest 설정, import 규칙 검사 도구 계약
- [x] FastAPI 서버(`127.0.0.1` 바인딩, Host·Origin 검사)와 React + TypeScript 셸
- [x] `AGENTS.md`의 환경·실행 명령(설치, 실행, 테스트, lint, type-check) 갱신

## 3. 공용 핵심

- [x] 메일 저장소: SQLite 스키마와 마이그레이션, 원본 파일 저장(해시 이름)
- [x] 작업 실행기: 묶음 처리, 데이터와 진행 위치를 한 트랜잭션으로 저장, 재개, 일시정지, 실패 메일 격리
- [x] 이벤트: 메일 수집됨, 메일 등재됨 등
- [x] LLM 게이트웨이 기본: OpenAI 호환·Claude 방식, 단계별 모델 설정, 허용 데이터 등급 차단, API 키를 Windows 자격 증명 관리자에 보관 ([명세](../product-specs/llm-settings-spec.md))

## 4. 수집과 정규화 ([명세](../product-specs/ingestion-spec.md))

- [x] PST 어댑터: 순차 읽기, 본문 처리 순서(순수 RTF는 striprtf 변환 포함), cp949 디코딩, 임베디드 msg
- [x] COM 어댑터: 증분 읽기, `.msg` 저장, 자동 실행 규칙, 재시도와 PST 대체
- [x] 사본 통합(SearchKey, Message-ID), 메일함 삭제·이동 기록(폴더별 EntryID 목록 비교, 수정 시각만으로는 감지 안 됨), 플래그·범주 가벼운 기록
- [x] 스레드 복원(Conversation Index → 헤더 → 제목 보조), 가지와 파생 스레드
- [x] 인용 분리(Outlook HTML 구조 + 한국어 규칙), 원본 매칭과 복원된 메일, 끼워 넣은 답변
- [x] 메일별 OKF Markdown 생성
- [x] Outlook 범주(categories) 기록: COM은 목록의 `Categories` 열로 기록한다. PST는 pypff가 이름-ID 대응표의 항목을 내주지 않아 비워 둔다
- [x] 실제 Outlook 시험 재확인: 새 샘플 201통, ground truth 일치, 시험이 띄운 Outlook이 끝난 뒤 종료됨
- [x] 회사 PC에서 COM 보안 경고 확인(경고 없이 COM 사용 가능)

## 5. 등재 판정과 판단 요청 ([등재](../product-specs/triage-spec.md), [판단](../product-specs/decision-request-spec.md))

- [x] 설계 확정: [등재 판정과 판단 요청](../design-docs/triage-design.md). LLM 제외는 바로 적용하고 다음 날 알린다. 단순 알림 메일 QA는 품질 평가에서 뺀다
- [x] 규칙 판정, 로컬 LLM 판정(`gemma4:e4b`), 등재된 스레드 상속
- [x] 판단함 기본 화면, 아침 Windows 알림(`mailmgr notify`), 하루 10개·7일 만료, 응답을 사용자 입력으로 저장
- [x] 제외함과 되돌리기
- [x] 아침 알림 작업 스케줄러 등록(9단계와 함께)
- [ ] 판단 응답을 장기 메모리에 반영(메모리 기능 단계에서)

## 6. 첨부와 이미지 ([명세](../product-specs/attachment-spec.md))

- [x] 설계 확정: [첨부와 이미지 텍스트화](../design-docs/attachments-design.md). docling 대신 형식별 추출기(torch 충돌)
- [x] 장식 이미지 판별(크기 기준, 반복 여부만으로는 거르지 않음), 같은 해시 이미지는 한 번만 텍스트화. 샘플 서명 로고 6종이 정답 역할과 맞는다
- [x] 첨부 문서 텍스트 추출(python-docx·openpyxl·pypdfium2·HTML). 파일로 붙은 `.msg`·`.eml`은 메일로 읽어 본문과 그 안의 첨부를 텍스트로 바꾼다(샘플 N01-06~09, QA-B10-15·16). 정답 문서 57개와 평균 0.992
- [x] 내용 이미지·스캔 PDF 텍스트화(로컬 `qwen3-vl:8b-instruct`)와 원래 위치 삽입. 순수 RTF 본문의 `\pict` 이미지도 대상에 넣는다. OCR 병행은 품질이 부족한 사례가 모이면 다시 본다
- [x] 긴 첨부 요약을 AI층에 저장(로컬 `gemma4:e4b`)
- [x] 비전·요약 작업을 무거운 작업 시간에 돌리기(9단계 야간 빌드). GPU 임대는 7단계에서 붙였다

## 6.5 계층별 메일 문서 ([ADR-0009](../design-docs/adr/0009-layered-mail-documents.md))

- [x] 정규화 버그 수정: 병합 칸 채우기(본문 HTML·순수 RTF·Word·Excel), 레이아웃 표 풀기(N02 계열), 순수 RTF 표 머리 행(C01-M05·C02-M06), 서명 떼어 내기
- [x] 원본 파일 폴더 `okf/files/`, 메일 Markdown에 원본 이미지·첨부 링크, 첨부 텍스트 문서(`AttachmentText`)
- [x] interpretation 모듈: 이미지 설명·첨부 설명(해시 단위), 본문과의 관계·메일 요약(메일 단위), 메일 해석 문서(`MailInterpretation`)
- [x] Ollama 고유 연결(단계별 문맥 길이), 생각 모드 유지(지원 모델), 모든 LLM 단계 재시도(최대 3번)
- [x] 비교 리포트(원본 ↔ 메일 Markdown·메일 해석 문서) 다시 만들기

## 7. 임베딩 ([설계](../design-docs/search-index-design.md))

- [x] GPU 순서(임대·`keep_alive: 0`)는 GPU를 쓰는 단계(임베딩, 비전 모델)를 만들 때 작업 실행기에 붙인다
- [x] torch GPU판 색인 고정(`[tool.uv.sources]`, PyTorch cu130 색인). PyPI CPU판으로 바뀌는 문제(PoC-4)
- [x] KURE-v3 1024차원 벡터 생성, 머리말(스레드 제목·메일 요약·관계 문장), 짧은 회신 제외 ([검색 명세](../product-specs/search-spec.md)의 색인 절)
- [x] 첨부·이미지 벡터(해시 단위), Kiwi 키워드 색인(`mail_fts`), 등재 상태 반영과 제외 시 삭제
- [x] 색인에 글 원문 두지 않기(위치만, 원문 없는 키워드 색인), 첨부 상한(벡터 앞 2,000토큰, 키워드 단어 100개)
- [x] 샘플 전체 색인 실측: 302통(등재 272·기록 전용 30), 청크 475개(메일 349·첨부 100·이미지 26), 21.6초, GPU 메모리 최대 2.7GiB, 변경 없을 때 다시 실행 2.5초. 짧은 회신 제외는 샘플에 해당 메일이 없었다

## 8. 초기 구축 UI와 PST 추가 ([명세](../product-specs/initial-build-spec.md), [설계](../design-docs/initial-build-design.md))

- [x] 초기 구축 1~5단계 화면(환경 점검, 임베딩 모델 선택·내려받기, LLM 연결, 메일 원천, 초기 적재), 단계별 진행률, 일시정지·재개, 실패 메일 목록과 다시 시도. 초기 적재는 해석까지 모두 한다. 6단계(일정 등록)는 9단계에서
- [x] 서버 안 작업 스레드와 빌드(적재 순서), 서버 재시작 뒤 이어하기
- [x] PST 추가·대기·등록 해제, 같은 PST 재추가 감지
- [x] "검색 색인 처음부터 다시 만들기" (설정 → 고급)
- [ ] 실제 Windows 파일 열기 창, Outlook 폴더 불러오기, 사내·외부 endpoint 키 저장은 회사 PC 시험(10단계)에서 확인

## 9. 일정 ([설계](../design-docs/schedule-design.md))

- [x] `mailmgr run hourly|nightly|sync`: 서버가 있으면 요청, 없으면 실행권을 잡고 직접 실행, 중복·겹침 건너뜀
- [x] 1시간·야간 빌드 순서(대기 PST → Outlook 동기화·대체 PST → 정규화 → 등재 판정 → 첨부 → 해석(야간만) → 메일 Markdown → 색인), 야간 동기화 실패를 아침 알림에
- [x] 작업 스케줄러 등록: 1시간 주기 작업, 02:00 작업(`StartWhenAvailable`), 아침 알림
- [x] 초기 구축 6단계(일정 등록), 메일 원천의 "지금 동기화"와 작업 상태, 설정 → 고급의 등록·해제
- [ ] 실제 이름으로 작업 등록 뒤 하룻밤 돌려 보기, Outlook 자동 실행·대체 PST 경로는 회사 PC 시험(10단계)에서 확인

## 10. 검증과 문서 동기화

- [x] P0 기능별 명세의 수용 기준 테스트(32개: 자동 25, 옵트인 1, 회사 PC 수동 5, P0 범위 밖 1. 복합명사 검색 미충족은 2글자 조각 색인으로 해결)
- [x] `ARCHITECTURE.md` → `overview/` 동기화, `AGENTS.md` 개요 재검토, `CHANGELOG.md`
- [x] 오프라인 기간(3개월) 밖 메일을 `outside_offline_window`로 구분(받은 시각과 폴더의 가장 오래된 메일 비교, 수집 마이그레이션 v4)
- [x] 대용량 성능 확인: 합성 메일 5만 통(LLM 없이 코드로 생성, `MAILMGR_TEST_SCALE=1`). 바뀐 것 없는 1시간 빌드 28초, 새 메일 50통 1시간 빌드 41초, 초기 구축의 LLM 밖 단계 합계 약 26분(정규화 4.7분, Markdown 9.7분, 색인 7.9분), 실제 KURE 39조각/초(5만 통 약 22분), 메모리 최대 0.7GiB(KURE 제외), DB 365MiB. 메일 해석 LLM은 샘플 통당 약 7초로 5만 통이면 약 4일이라 해석 시간대(기본 02:00~07:00)에 최근 메일부터 며칠에 걸쳐 하도록 바꿨다
- [ ] 회사 PC 설치 시험([절차](2026-11-09-company-pc-install-test.md)): 설치, 실제 PST·Outlook 초기 구축, 하룻밤 정기 실행
- [ ] 회사 메일 환경(Exchange Online) 확인: 기존 Outlook(확인), 캐시 모드 오프라인 유지 3개월(확인), COM 사용 가능·임시 보관함 쓰기 가능·폴더 이동 시 EntryID 바뀜·SearchKey 유지(확인), 캐시 기간 밖 메일의 사라짐 표시, Outlook 자동 실행과 대체 PST([참고](../references/pst-outlook-reference.md#회사-메일-환경-2026-11-09-사용자-확인))
