# 기능 요구사항

이 폴더는 기능별 요구사항과 검증 가능한 수용 기준을 관리한다. 전체 그림은 개요 명세에서 시작한다.

## 문서

- [이메일 매니저 개요 명세](email-manager-spec.md) - 목적, 운영 환경, 단계별 범위와 기능별 명세 지도

### P0 수집 기반

- [초기 구축과 PST 추가](initial-build-spec.md) - 첫 실행 UI 구축, PST 추가, 이어하기
- [메일 수집과 정규화](ingestion-spec.md) - COM·PST 수집, 일정, 스레드·인용·사본, 메일별 Markdown
- [등재 판정](triage-spec.md) - 등재·기록 전용·제외 판정, 사용자 등재 규칙 관리·미리보기·기존 메일 적용
- [판단 요청](decision-request-spec.md) - 판단함과 아침 알림, 응답의 장기 보관
- [첨부와 이미지 텍스트화](attachment-spec.md) - 첨부 문서·내용 이미지·압축 안 파일 텍스트화와 요약, 확장자 거르기
- [LLM 연결과 단계별 설정](llm-settings-spec.md) - OpenAI·Claude 방식 연결, 단계별 모델 설정, 데이터 경계

### P1 검색

- [검색](search-spec.md) - 질의 변환, 계층 색인, 하이브리드 검색, 리랭킹, 품질 평가
- [메일 뷰어](mail-viewer-spec.md) - 등재 메일 메일함 목록, Outlook과 같은 렌더링, 출처 위치 강조, 스레드 카드 탭

### P2 에이전트 질의응답

- [질문 탭(에이전트)](agent-qa-spec.md) - 도구 선택, 다시 검색, 근거 확인, 이어 묻기, 출처 달린 답변, 답변 평가
- [질문 탭 / 명령과 회신 인터뷰](reply-interview-spec.md) - 자동 완성, 색칩, 회신 방안 확인과 초안 작성
- [사용자 프로필](user-profile-spec.md) - 사용자 이름·이메일 주소 입력과 앱 전체의 내 주소 판정

### P3 업무 보조

- [LLM 위키와 스레드 요약](wiki-spec.md) - 스레드 관계도 중심 위키층
- [토픽과 토픽 다이제스트](topic-spec.md) - 토픽 매칭과 누적 요약 탭
- [회신 필요와 초안](reply-draft-spec.md) - 회신 필요 판단, 페르소나 초안, 승인 후 임시 보관함 저장
- [액션 아이템](action-item-spec.md) - 해야 할 일 추출과 완료 추적

### P4 지식층

- [장기 메모리와 시간·상태](memory-spec.md) - 근거·유효 기간이 있는 기억
- [인물과 연관 관계](people-relations-spec.md) - 사람 탭과 인물 카드(먼저 구현), 인물 통합, 엔티티 추출, 관계도
