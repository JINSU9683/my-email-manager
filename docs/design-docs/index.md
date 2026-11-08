# 설계 문서

이 폴더는 주요 설계 결정과 선택 근거를 관리한다.

## 문서

- [결정 기록 (ADR)](adr/index.md) - 되돌리기 어려운 핵심 결정과 그 이유
- [기술 스택](tech-stack-design.md) - 영역별 채택 기술, 선택 이유, 교체 가능성
- [모듈 구조](module-structure-design.md) - 패키지 구조, 공용 핵심의 포트·이벤트(아웃박스), 작업 실행 방식, import 규칙 계약
- [데이터 모델](data-model-design.md) - 4계층과 사용자 입력의 표 구조, 메일·사본 식별, 원본 파일 보관 방식
- [수집과 정규화](ingestion-design.md) - COM·PST 어댑터, 증분과 이동·삭제 감지, 본문 추출, 스레드 복원, 인용 분리
- [메일 Markdown](mail-markdown-design.md) - 메일별 OKF Markdown 형식과 탐색용 index.md 구조
- [등재 판정과 판단 요청](triage-design.md) - 규칙·스레드 상속·로컬 LLM 판정 순서, 판단 요청 묶기·하루 한도·만료, 제외함, 아침 알림
- [첨부와 이미지 텍스트화](attachments-design.md) - 형식별 문서 추출, 장식 이미지 판별, 로컬 비전 모델 텍스트화, 해시 단위 재사용, 요약, 메일 Markdown 삽입

<!-- 문서 생성 시 제목·상대경로·짧은 설명을 추가 -->
