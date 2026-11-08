# 설계 문서

이 폴더는 주요 설계 결정과 선택 근거를 관리한다.

## 문서

- [결정 기록 (ADR)](adr/index.md) - 되돌리기 어려운 핵심 결정과 그 이유
- [기술 스택](tech-stack-design.md) - 영역별 채택 기술, 선택 이유, 교체 가능성
- [모듈 구조](module-structure-design.md) - 패키지 구조, 공용 핵심의 포트·이벤트(아웃박스), 작업 실행 방식, import 규칙 계약
- [데이터 모델](data-model-design.md) - 4계층과 사용자 입력의 표 구조, 메일·사본 식별, 원본 파일 보관 방식
- [수집과 정규화](ingestion-design.md) - COM·PST 어댑터, 증분과 이동·삭제 감지, 본문 추출, 스레드 복원, 인용 분리
- [메일 Markdown](mail-markdown-design.md) - 메일 Markdown·첨부 텍스트 문서(정규화층)와 메일 해석 문서(AI층) 형식, 원본 파일 폴더, 탐색용 index.md
- [등재 판정과 판단 요청](triage-design.md) - 규칙·스레드 상속·로컬 LLM 판정 순서, 판단 요청 묶기·하루 한도·만료, 제외함, 아침 알림
- [첨부와 메일 해석](attachments-design.md) - 첨부 텍스트 추출·장식 이미지 판별(정규화층), 이미지·첨부 설명·본문과의 관계·메일 요약(AI층), LLM 재시도 규칙

- [검색 색인 생성](search-index-design.md) - 색인 단위와 벡터 텍스트(머리말), 청크 나누기, 짧은 회신 제외, Kiwi 키워드 색인, 등재 상태 반영, 모델 고정, GPU 임대

<!-- 문서 생성 시 제목·상대경로·짧은 설명을 추가 -->
