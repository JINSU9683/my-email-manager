---
type: Design
title: 메일 뷰어
description: 원본 본문(HTML·RTF·텍스트)을 Outlook과 같은 모양으로 보여 주는 방법, 본문 이미지·첨부 미리보기, 외부 이미지 차단과 스크립트 격리, 근거 위치 강조
status: accepted
last_updated: 2026-11-09
---

# 메일 뷰어

[메일 뷰어 명세](../product-specs/mail-viewer-spec.md)를 구현하는 방법이다(P1). 검색 결과와(P1) 답변의 출처(P2)에서 연다. 메일 Markdown(정규화층)은 모델 결과 없이 새 본문만 담은 문서이므로, 뷰어는 Outlook과 같은 모양을 위해 **원본층의 본문**을 보여 준다([ADR-0009](adr/0009-layered-mail-documents.md)).

## 모듈

| 위치 | 하는 일 |
|---|---|
| `features.viewer` | 뷰어용 메일 읽기 모델 조립, 본문 HTML 만들기(원본 → 안전한 HTML), 근거 위치 찾기 |
| `features.ingestion` | `MailReadPort` 구현: 원본 개체에서 본문(HTML·RTF·텍스트)·문자셋·첨부 목록·본문 이미지 위치를 꺼내 준다. 원본을 읽는 코드(`body.py`)를 그대로 쓴다 |
| `app/viewer_api.py` | 메일·본문·이미지·첨부 API(127.0.0.1, 기존 Host·Origin 검사) |
| `web/` 메일 뷰어 화면 | 머리글, 본문 iframe, 첨부 목록과 미리보기, 스레드 목록 |

viewer는 ingestion을 import하지 않는다. 조립 계층이 `MailReadPort` 구현을 넘긴다([모듈 구조](module-structure-design.md#포트-coreports)).

## 화면

- **머리글**: 제목, 보낸 사람(이름·주소), 받는 사람·참조(10명 넘으면 접기), 보낸·받은 시각(로컬 시각), 등재 상태, 범주, 메일함 위치(폴더·사본 상태, 예: "메일함에서 사라짐", "오프라인 기간 밖").
- **본문**: 아래 규칙으로 만든 HTML을 iframe에 넣는다. 표·서식·글꼴·색은 원본 그대로 둔다. iframe 높이는 본문 문서 높이에 맞춰 늘려(늦게 오는 이미지도 따라감) Outlook처럼 본문 전체가 화면 흐름에 보이게 한다. 가로로 넓은 본문만 iframe 안에서 가로 스크롤한다.
- **첨부**: Outlook처럼 머리글 바로 아래, 본문 위에 한 줄 칩(아이콘 또는 썸네일, 파일 이름, 크기)으로 둔다(2026-11-09 사용자 요청). 칩을 누르면 미리보기가 칩 줄 아래에 열린다. 파일 이름, 크기, 형식. 이미지는 썸네일과 큰 미리보기, PDF는 브라우저 내장 뷰어로 미리보기, 그 밖의 형식은 내려받기만. 첨부 텍스트 문서·메일 해석 문서가 있으면 링크를 단다. 첨부된 메일(`.msg`·`.eml`)은 같은 뷰어로 연다.
- **스레드**: 옆에 같은 스레드의 메일 목록(시각·보낸 사람·요약 한 줄). 누르면 그 메일로 바뀐다.
- **해석 요약**: 메일 해석 문서가 있으면 머리글 아래에 100자 요약을 접힌 상자로 보인다("AI 요약" 표시). 원본 본문과 섞지 않는다.

## 본문 만들기

1. **원본 고르기**: `MailReadPort`가 원본 개체에서 HTML 본문(`PR_HTML`) → RTF에서 꺼낸 HTML(캡슐화된 HTML) → 순수 RTF → 텍스트 순서로 첫 번째 있는 것을 준다. 정규화가 쓰는 `body.py`와 같은 추출을 쓴다. 복원된 메일(원본 없음)은 정규화한 새 본문 Markdown을 HTML로 바꿔 보이고 "원본 없음(인용에서 복원)"을 표시한다.
2. **문자셋**: HTML·텍스트의 문자셋 표시(`PR_INTERNET_CPID`, HTML `meta charset`)를 읽는다. `ks_c_5601-1987`·`euc-kr`은 `cp949`로 디코딩한다. 표시가 없으면 UTF-8, 실패하면 cp949, 그래도 실패하면 대체 문자로 읽는다.
3. **순수 RTF**: 지금 정규화가 순수 RTF를 텍스트·표로 읽는 규칙을 써서 단락·표·글꼴 굵기·기울임·밑줄·색만 HTML로 옮긴다. 병합 셀은 표 전체의 칸 경계(`\cellx`)로 열을 정해 넓은 칸·`\clmgf`/`\clmrg`는 colspan, `\clvmgf`/`\clvmrg`는 rowspan으로 옮긴다(Word가 보내는 주간 보고 표가 이 형태다). RTF 그림(`\pict`)은 본문 이미지와 같이 원래 자리에 넣는다. 완전한 RTF 렌더러는 쓰지 않는다(Outlook과 다를 수 있는 부분은 이 경로뿐이다).
4. **텍스트**: `<pre>`가 아니라 줄바꿈을 지키는 `<div style="white-space:pre-wrap">`로 넣고, URL만 링크로 바꾼다.
5. **본문 이미지**: `cid:` 참조를 `/api/mails/{id}/images/{해시}`로 바꾼다. 원본 파일 보관소(해시)에서 그대로 내준다. `Content-Location` 참조와 RTF 그림도 같은 방식이다.
6. **정리(서버)**: `nh3`(Rust ammonia 바인딩)로 허용 목록 정리를 한다. 허용: 서식·표·목록·이미지·링크 태그, `style`·`class`·`width`·`align` 같은 표시 속성. 버림: `script`, `iframe`, `object`, `embed`, `form`, `base`, `meta refresh`, 모든 `on*` 속성, `javascript:`·`vbscript:` 주소. 원본에 있던 `<style>` 블록은 Outlook 모양에 필요하므로 남기되 `@import`와 `url(...)`의 외부 주소를 지운다.
7. **링크**: 모든 `<a>`에 `target="_blank" rel="noopener noreferrer"`를 단다. `mailto:`는 그대로 둔다.

## 격리와 외부 이미지

- 본문은 `/api/mails/{id}/body` 별도 문서로 내주고 iframe `sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"`에 넣는다. `allow-scripts`가 없으므로 본문 스크립트는 실행되지 않는다. `allow-same-origin`은 부모 화면이 근거 위치를 찾아 강조하려고 둔다(스크립트가 없으므로 본문이 부모에 접근할 길은 없다).
- 본문 응답에 CSP 머리글: `default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; font-src 'self' data:; frame-ancestors 'self'`. 그래서 서버 정리를 빠져나간 외부 이미지·글꼴·스크립트도 브라우저가 요청하지 않는다.
- **외부 이미지**: 기본은 차단한다. 본문에 외부 이미지가 있으면 머리글에 "외부 이미지 N개 차단됨 · 표시"를 보인다. 누르면 같은 본문을 `?external=1`로 다시 받는다. 이때만 CSP `img-src`에 `https:`를 더한다. 선택은 메일마다이고 저장하지 않는다.
- 첨부 미리보기도 `Content-Disposition: inline`은 이미지·PDF에만 쓰고, 나머지는 `attachment`로 내려받게 한다. 응답에 `X-Content-Type-Options: nosniff`.

## 근거 위치 강조

- 검색 결과·답변 출처는 조각 위치(칸·시작·끝, [검색 색인 생성](search-index-design.md))를 갖는다. 조각 위치는 정규화한 새 본문 기준이고 원본 HTML의 위치와 다르므로, 뷰어는 그 조각의 글을 원천에서 다시 조립해 앞쪽 몇 문장을 iframe 문서에서 글자로 찾는다(공백·줄바꿈 무시).
- 찾으면 그 부분에 강조 표시를 입히고 스크롤한다. 못 찾으면(예: 표 안 글이 나뉨) 가장 긴 맞는 문장을 강조하고, 그래도 없으면 강조 없이 연다.
- 첨부·이미지 조각이면 첨부 목록의 그 파일을 강조하고 첨부 텍스트 문서 링크를 연다.

## 시험

- 문자셋: `ks_c_5601-1987` HTML·텍스트 본문이 깨지지 않음(합성 메일, 샘플에 없음).
- 본문 고르기 순서, 복원된 메일 표시, 순수 RTF 표·그림, 텍스트 본문 줄바꿈.
- 정리: `script`·`on*`·`javascript:`·`iframe`·`form`이 빠짐, `style` 블록의 외부 `url()`이 빠짐, 표·서식은 남음.
- 격리: 본문 응답 CSP·nosniff 머리글, 외부 이미지가 있는 메일을 브라우저(Playwright)로 열어 외부 요청이 0건, "표시"를 누른 뒤에만 요청됨, 본문 스크립트가 실행되지 않음(수용 기준).
- `cid:` 이미지와 RTF 그림이 원래 자리에 보임, 이미지·PDF 미리보기, 그 밖의 첨부는 내려받기.
- 근거 강조: 조각 글 찾기(공백 차이, 표 안 글).
- 수동: 샘플 PST 사본을 실제 Outlook에 붙여 20통을 나란히 비교(수용 기준, [절차와 목록](../exec-plans/2026-11-09-viewer-outlook-comparison.md)). 회사 PC에서는 실제 메일 몇 통만 같은 방법으로 본다.

## 대안과 선택 이유

- **메일 Markdown을 보여 주기**: 이미 있지만 인용·서명·표 서식이 바뀐 문서라 "Outlook과 같은 모양" 기준을 못 맞춘다. 정규화층은 검색·해석용으로 두고 뷰어는 원본을 쓴다.
- **정리를 BeautifulSoup 허용 목록으로 직접 구현**: 새 의존성은 없지만 우회 사례를 다 막기 어렵다. 브라우저 쪽 격리(sandbox, CSP)와 함께 검증된 정리기(`nh3`)를 쓴다. 새 의존성은 [기술 스택](tech-stack-design.md)에 기록한다.
- **iframe `srcdoc`**: 별도 주소가 없어 CSP 머리글을 줄 수 없다. 본문을 별도 응답으로 내준다.
