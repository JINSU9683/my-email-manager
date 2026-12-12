---
okf_version: "0.2"
---

# 프로젝트 문서

프로젝트의 요구사항·설계·아키텍처·보안·실행 계획을 관리하는 OKF 문서 번들이다.

## 핵심 문서

프로젝트 전반에 적용되는 정책과 현재 상태를 담은 문서다. 작업 성격에 맞는 문서만 선택해 읽는다.

- [문서 관리 정책](documentation-policy.md) - 문서 생성·수정·삭제·갱신 규칙
- [현재 시스템 구조](ARCHITECTURE.md) - 아키텍처, 모듈 역할, 데이터 흐름 및 구현 상태
- [응답성 지침](responsiveness-policy.md) - 서버 멈춤·긴 쓰기 잠금·느린 조회를 막는 코드·시험 규칙과 고치는 순서
- [보안 정책](SECURITY.md) - 보안 원칙과 위협 모델
- [릴리스 이력](CHANGELOG.md) - 버전별 주요 변경 사항
- [용어집](GLOSSARY.md) - 도메인 공식 용어와 피해야 할 표현

## 문서 분류

유형별 상세 문서가 모인 하위 폴더다. 각 폴더의 index.md에서 필요한 문서를 찾는다.

- [기능 요구사항](product-specs/index.md) - 요구사항과 수용 기준
- [설계 문서](design-docs/index.md) - 주요 설계 결정과 근거
- [참고 자료](references/index.md) - 외부 API·라이브러리·기술 자료
- [실행 계획](exec-plans/index.md) - 단계별 작업 계획과 진행 상태
