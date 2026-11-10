---
type: Execution Plan
title: Office 보안 문서 추출 구현과 검증
description: 작업 O의 단계별 구현과 합성 문서·실제 Office 검증 근거
status: completed
last_updated: 2026-11-10
---

# Office 보안 문서 추출

- [x] 첨부 설계·명세·보안 정책 확정
- [x] 바이트 판별·PPTX·판별 유형 및 Office 상태 마이그레이션
- [x] Office 포트·COM 어댑터·격리 프로세스·임시 원본 수명
- [x] 초기·물결·정기 실행 연결, 설정·환경 점검·대기 수 표시
- [x] 전체 Python·웹 검사와 실제 Office 옵트인 시험
- [x] 현재 구조·HTML 개요서·변경 이력 정합성

회사 DRM은 개발 PC에 없어 [회사 PC 시험](2026-11-09-company-pc-install-test.md)에서 숫자·예/아니오만 회수한다. 일반 Office 시험은 합성 문서만 만들고 Outlook·PST에는 COM으로 접근하지 않는다.

## 확인 근거

- 최종 `uv run pytest`: 570 passed, 27 skipped, 182.71초. 샘플 정답 첨부 비교(`test_document_text_matches_ground_truth`)는 유사도 0.94 기준을 그대로 통과했다. `uv run ruff check .`, `uv run ruff format --check .`, `uv run lint-imports`(3 계약 유지), `uv run mypy`(123 소스 파일) 모두 통과했다.

- 변경 전 옛 `.doc/.xls/.ppt` 지원은 0/3, PPTX 추출은 미지원이었다. 변경 후 실제 Office 합성 옛 문서는 3/3에서 기대한 본문 문자열을 확인했고, 암호화 DOCX는 1/1 protected, 기존 PowerPoint를 열어 둔 보존 시험은 1/1 통과했다. 서로 다른 실행 시점의 시간을 속도 개선 수치로 비교하지 않는다.
- `MAILMGR_TEST_OFFICE=1 uv run pytest tests/features/attachments/test_office_live.py -p no:faulthandler --durations=5`: 5 passed, 41.31초. Word 9.37초·Excel 6.30초·PowerPoint 7.67초·암호 DOCX 6.69초·사용자 PowerPoint 보존 7.80초. pytest의 Windows 첫 기회 COM 예외 덤프를 끄는 플러그인 옵션이며 검증 assertion은 모두 실행한다.
- 실제 시험 후 Word·Excel·PowerPoint 프로세스 잔여 각각 0개. 단위 시험은 임시 원본 삭제, 크기 제한, 시간 초과 시 소유 핸들만 종료, 공유 PowerPoint Quit 금지·전역 설정 복원, 처리 중 사용자 문서가 생긴 경우 소유권 해제, 실패 격리·재시도, 이전 판 재처리와 MIME 오표기를 검증한다.
- `npm run lint`, `npm run typecheck`, `npm run build` 통과. OKF frontmatter·관련 링크·실행 계획 인덱스 및 HTML 파싱 확인, `git diff --check` 통과, 변환 저장 호출이 운영 어댑터에 없는 것을 확인했다.
- 실제 DRM과 사내 IRM 권한은 개발 PC에서 검증할 수 없다. Office 취약점·보호된 보기 미적용 위험은 남으며, 공유 PowerPoint가 COM 내부에서 완전히 멈추면 사용자 앱을 강제 종료하지 않는다. 임시 파일 잠금 해제 실패는 일반화한 항목 실패로 남기고 다음 서버 시작 때 잔여 파일을 청소한다.
