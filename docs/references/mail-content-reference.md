---
type: Reference
title: 메일 본문·첨부 처리와 렌더링
description: 인용 분리, 근사 중복, 문서 변환, 한국어 OCR, 로컬 비전 모델, HTML 정제
last_verified: 2026-11-08
---

# 메일 본문·첨부 처리와 렌더링

정규화·첨부 처리·메일 뷰어가 쓰는 외부 라이브러리와 모델이다. 버전·날짜는 2026-11-08 조사 기준이다.

## 인용 분리와 중복

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| mail-parser-reply | 텍스트 인용 분리(한국어 규칙 포함, 작성자 미검증 표시) | MIT | [GitHub](https://github.com/alfonsrv/mail-parser-reply) |
| talon, quotequail | Outlook HTML 인용 구조 판별 로직 참고 | Apache-2.0, MIT | [talon](https://github.com/mailgun/talon), [quotequail](https://github.com/closeio/quotequail) |
| datasketch | MinHash 기반 근사 중복 탐지 | MIT | [GitHub](https://github.com/ekzhu/datasketch) |

- Outlook HTML 구조(구분선, 헤더 블록)로 먼저 자르고, 텍스트는 규칙으로 처리한다.
- 한국어 Outlook 인용 머리글("-----원본 메시지-----", "보낸 사람:", "받는 사람:", "참조:", "제목:", "보낸 날짜:")은 규칙을 직접 추가하고 검증해야 한다.

## 첨부 문서와 이미지

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| docling | PDF·Office → Markdown(표 포함) | MIT | [GitHub](https://github.com/docling-project/docling), [지원 포맷](https://docling-project.github.io/docling/usage/supported_formats/) |
| markitdown | 가벼운 대체 변환기 | MIT | [GitHub](https://github.com/microsoft/markitdown) |
| PaddleOCR (PP-OCRv5 한국어) | 한국어 OCR | Apache-2.0 | [GitHub](https://github.com/PaddlePaddle/PaddleOCR), [한국어 모델](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec) |
| Ollama `qwen3-vl:8b`, `gemma4:e4b` | 내용 이미지 설명(로컬 비전 모델) | Apache-2.0 | [qwen3-vl](https://ollama.com/library/qwen3-vl), [gemma4](https://ollama.com/library/gemma4) |

- 8GB VRAM에서는 비전 모델을 한 번에 하나만 올린다. 한국어 품질은 실제 메일 이미지로 비교해 고른다.

## 렌더링

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| DOMPurify | 메일 HTML 정제 | Apache-2.0 / MPL-2.0 | [GitHub](https://github.com/cure53/DOMPurify) |

- 서버에서 `cid:` 이미지 주소를 앱 내부 주소로 바꾸고, 원격 이미지는 기본 차단한다.
- 정제한 HTML은 스크립트를 허용하지 않는 sandbox iframe에 넣는다.
- bleach는 2026-06에 유지보수가 중단되어 쓰지 않는다.
