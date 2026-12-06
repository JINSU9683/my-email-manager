# 결정 기록 (ADR)

되돌리기 어렵고, 맥락 없이는 의외로 보이며, 실제 대안 사이에서 고른 결정만 기록한다.

## 문서

- [ADR-0012: LLM 접근 제한을 네트워크에서 관리](0012-network-managed-api-access.md) - 회사 메일 차단 옵션·검사 제거, ADR-0001의 LLM 데이터 경계 부분 대체
- [ADR-0001: 1인용 로컬 우선, 데이터 경계](0001-local-first-single-user.md) - LLM 데이터 등급 차단 부분은 ADR-0012로 대체됨, 로컬 실행 원칙 유지
- [ADR-0002: 4계층 데이터 분리](0002-four-layer-data.md) - 원본·정규화·AI·위키 계층과 사용자 입력의 역할·신뢰 순서
- [ADR-0003: Outlook 비간섭](0003-outlook-non-interference.md) - (대체됨 → ADR-0004)
- [ADR-0004: Outlook 접근 원칙과 메일 수집 경로](0004-outlook-access-and-ingestion.md) - COM 증분 읽기 주 경로, PST 직접 읽기 보조 경로, COM 허용 범위
- [ADR-0005: 모듈러 모놀리스](0005-modular-monolith.md) - 공용 핵심과 독립 기능 모듈, 포트·이벤트로만 연결
- [ADR-0006: SQLite 단일 저장소](0006-sqlite-single-store.md) - 별도 벡터 DB·그래프 DB 없이 SQLite로 기준 저장소, 하이브리드 검색 색인, 관계 그래프 구성
- [ADR-0007: 로컬 웹앱과 자체 UI](0007-local-web-app.md) - FastAPI + React 로컬 웹앱, 기성 RAG 앱·Outlook 추가 기능 미채택
- [ADR-0008: 임베딩 모델은 초기 구축 때 고정](0008-embedding-model-fixed-at-setup.md) - 임베딩 모델을 처음 한 번만 고르고 운영 중에는 바꾸지 않음
- [ADR-0009: 메일 문서를 계층별로 나누고 원본 파일을 okf/files로 노출](0009-layered-mail-documents.md) - 메일 Markdown(정규화층)과 메일 해석 문서(AI층) 분리, 첨부·이미지 원본 링크
- [ADR-0010: 사용자 설정을 설정 폴더(YAML·Markdown)로 분리](0010-settings-folder-and-prompt-files.md) - LLM 연결·단계·프롬프트, 화면·앱 설정, 등재 규칙을 mail.db 밖 파일로 관리
- [ADR-0011: 로컬 모델은 별도 모델 프로세스에서](0011-model-process.md) - 임베딩·토큰 세기·Kiwi·리랭커를 서버 밖 프로세스로 옮겨 화면 요청이 모델 불러오기에 멈추지 않게 함
- [ADR-0013: 질문 탭 에이전트는 메인 ReAct와 서브 에이전트로, 대화는 자체 표에](0013-agent-structure.md) - LangGraph 직접 구성, 코드가 강제하는 답변 규칙, 체크포인터 대신 qa 소유 표
- [ADR-0014: AI층의 해석 단위를 스레드로 올리고 스레드 카드를 공통 원천으로](0014-thread-card-as-extraction-unit.md) - 메일별 요약 대신 스레드 카드 하나, 근거 문장이 확인된 항목만 저장, 스레드 요약·액션 아이템·메모리의 공통 원천(일부 대체: [ADR-0016](0016-incremental-issue-cards.md))
- [ADR-0015: 질문 대화의 문맥 전체를 이어 쓰고 별도 chat.db에 저장](0015-chat-transcript-store.md) - 도구 결과까지 이어지는 문맥과 Claude Code식 압축, 읽은 원문을 대화와 함께 저장, 메일 DB와 분리
- [ADR-0016: 스레드 카드를 이슈 목록으로 두고 첫 카드 뒤에는 고친다](0016-incremental-issue-cards.md) - 이슈 단위 스레드 카드, 변경 목록(방식 C), 자료 예산 묶음, LangGraph 갱신 에이전트. ADR-0014의 전체 재생성 규칙 부분 대체
