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
| PaddleOCR (PP-OCRv5 한국어) | 한국어 OCR(대체 경로) | Apache-2.0 | [GitHub](https://github.com/PaddlePaddle/PaddleOCR), [한국어 모델](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec) |
| Ollama `qwen3-vl:8b-instruct` | 내용 이미지 텍스트화·설명(기본 로컬 비전 모델) | Apache-2.0 | [qwen3-vl](https://ollama.com/library/qwen3-vl) |
| Ollama `gemma4:e4b` | 비전 모델 후보(미검증) | Apache-2.0 | [gemma4](https://ollama.com/library/gemma4) |

- 8GB VRAM에서는 비전 모델과 임베딩 모델(KURE-v3)을 함께 올릴 수 없다. GPU 작업은 한 번에 한 모델씩 순서대로 하고, 다른 단계로 넘어가기 전에 Ollama 모델을 내린다(`keep_alive: 0` 또는 `ollama stop`).
- `qwen3-vl:8b` 기본 태그는 생각(thinking) 모델이다. Ollama 0.31.1에서는 `think: false`가 적용되지 않아 생각만 출력하다 길이 제한에 걸렸다. 생각 단계가 없는 `-instruct` 태그를 쓴다.
- PaddleOCR 3.x(paddlepaddle 3.3 CPU)는 oneDNN 경로에서 `NotImplementedError`가 나므로 `enable_mkldnn=False`로 만든다.

## PoC-6 결과 (2026-11-08, RTX 3070 Ti, Ollama 0.31.1)

스크립트는 `poc/poc6_image_text.py`다. 샘플 PST에는 한국어 스크린샷이 없어서, 정답을 아는 한국어 이미지 3장(문단, 표, 13px 작은 글씨 결재 화면)을 맑은 고딕으로 만들어 글자 정확도를 쟀다. 샘플 PST의 실제 이미지 5장(사진, 그래프, 간트 차트)은 출력을 눈으로 비교했다. 누락·오인식률은 정답 글자 중 옮기지 못했거나 틀린 비율이며, 모델이 덧붙인 설명은 벌점에 넣지 않았다.

| 방식 | 문단 | 표 | 작은 글씨 | 이미지당 시간(중앙값) | 비고 |
|---|---|---|---|---|---|
| `qwen3-vl:8b-instruct`(GPU, 6.4GB 전부 GPU) | 0.0 | 0.0 | 0.0 | 2.2초 | 표를 Markdown 표로 재구성, 사진·그래프 설명 생성 |
| PaddleOCR 한국어(CPU) | 0.0 | 0.017 | 0.009 | 5.9초 | 줄 단위 텍스트만, 구조·설명 없음. 그래프 눈금에서 잡음 |
| `qwen3-vl:8b`(생각 모델) | 실패 | - | - | 42초 | 2장은 빈 출력(생각만 출력하다 길이 제한) |
| `gemma4:e4b` | 실패 | - | - | - | Ollama 0.31.1에서 모델 적재 중 llama-server 비정상 종료. 더 새로운 Ollama 필요 |

- 실제 이미지: qwen3-vl은 간트 차트의 작업명·진척률·발음 기호까지 맞게 옮겼지만, 날짜 칸 숫자를 실제보다 많이 만들어 냈다. 글자가 빽빽한 도표에서는 지어낸 글자가 섞일 수 있다.
- 결론: 기본 경로는 `qwen3-vl:8b-instruct`로 한다. 원문 글자 정확도가 중요한 이미지나 비전 모델 결과가 의심스러울 때 PaddleOCR 결과를 함께 저장해 검색 색인에 쓰는 방안은 첨부 처리 설계에서 정한다.
- 장식 이미지: 샘플 PST의 이미지 735개 중 고유 이미지는 30개였다. 그중 28개가 여러 메일에 반복됐고, 반복 이미지 대부분이 800px급 사진·도표였다(회신이 인용 이미지를 다시 담음). 서명 로고는 240x64, 1KB대였다. 그래서 장식 판별은 크기 기준으로 하고, 반복 이미지는 해시로 한 번만 처리한다.
- 회사 PC(A4000 16GB)와 실제 회사 스크린샷으로 다시 비교해야 한다.

## 렌더링

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| DOMPurify | 메일 HTML 정제 | Apache-2.0 / MPL-2.0 | [GitHub](https://github.com/cure53/DOMPurify) |

- 서버에서 `cid:` 이미지 주소를 앱 내부 주소로 바꾸고, 원격 이미지는 기본 차단한다.
- 정제한 HTML은 스크립트를 허용하지 않는 sandbox iframe에 넣는다.
- bleach는 2026-06에 유지보수가 중단되어 쓰지 않는다.
