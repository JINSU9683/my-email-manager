---
type: Reference
title: PST 파싱과 Outlook COM
description: libpff-python, 압축 RTF 처리, MAPI 식별자, Outlook COM 연동의 핵심 사실
last_verified: 2026-11-08
---

# PST 파싱과 Outlook COM

수집 모듈이 쓰는 외부 라이브러리와 데이터 포맷이다. 선택 이유는 [ADR-0004](../design-docs/adr/0004-outlook-access-and-ingestion.md)와 [기술 스택](../design-docs/tech-stack-design.md)에 있다. 버전·날짜는 2026-11-08 조사 기준이다.

## 라이브러리

| 이름 | 용도 | 라이선스 | 링크 |
|---|---|---|---|
| libpff-python (pypff) | PST/OST 파싱(1차 파서) | LGPL | [PyPI](https://pypi.org/project/libpff-python/), [GitHub](https://github.com/libyal/libpff) |
| compressed_rtf | PR_RTF_COMPRESSED 압축 해제 | MIT | [PyPI](https://pypi.org/project/compressed-rtf/), [GitHub](https://github.com/delimitry/compressed_rtf) |
| RTFDE | RTF 안에 캡슐화된 HTML·텍스트 추출 | LGPL | [GitHub](https://github.com/seamustuohy/RTFDE) |
| striprtf | 캡슐화되지 않은 순수 RTF를 텍스트로 변환 | BSD-3-Clause | [PyPI](https://pypi.org/project/striprtf/) |
| pywin32 | Outlook COM 자동화 | PSF | [GitHub](https://github.com/mhammond/pywin32) |
| extract-msg | 본문 처리 로직 참고용(GPL이라 직접 의존하지 않음) | GPL | [PyPI](https://pypi.org/project/extract-msg/) |

## 핵심 사실

- **pypff**: Windows 휠이 제공되어 빌드 없이 설치된다(Python 3.12, 버전 20260926 확인). 레코드셋으로 모든 MAPI 속성에 접근할 수 있다. 첨부 안의 메일(임베디드 msg)을 꺼내는 헬퍼는 없어 직접 탐색해야 한다.
  - 경로는 절대 경로로 넘긴다. 내부에서 `\\?\` 접두 경로를 쓰므로 `/`가 섞인 상대 경로는 열지 못한다.
  - `message.rtf_body`는 이미 압축을 푼 RTF를 돌려준다. 레코드셋의 PR_RTF_COMPRESSED(0x1009) 원값은 compressed_rtf로 풀어야 한다.
  - 메일 항목의 식별자(`identifier`)가 NID다. 스토어 RecordKey는 `file.message_store`의 레코드셋(0x0FF9)에 있고, 메일 항목 자체에는 없다.
- **식별자**([MS-PST ENTRYID](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-pst/9378e8b9-7b6a-45bf-a51a-f21daf24d9ce)): PST의 EntryID는 플래그 4바이트 + 스토어 RecordKey 16바이트 + NID 4바이트다. 파서가 얻은 NID로 EntryID를 다시 만들어 COM `GetItemFromID`로 원본을 찾을 수 있다.
- **사본 판별**: [PidTagSearchKey](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtagsearchkey-canonical-property)는 복사해도 바뀌지 않으므로 폴더·PST 간 사본을 묶는 키로 쓴다. Internet-Message-ID는 있을 때 보조 키로 쓴다.
- **변경 감지**: [PidTagLastModificationTime](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtaglastmodificationtime-canonical-property)은 저장할 때마다 갱신된다.
- **스레드**: [Conversation Index](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/tracking-conversations)를 1차 키, 메일 헤더(In-Reply-To, References)를 2차 키로 쓴다.
- **본문 처리 순서**: HTML 본문 → 압축 RTF를 풀어 RTFDE로 캡슐화된 HTML·텍스트 추출 → 순수 RTF면 striprtf(`encoding="cp949"`)로 텍스트 변환 → 텍스트 본문. PST에는 텍스트 본문(PR_BODY)이 아예 없을 수 있으므로, 텍스트 본문을 마지막 대체 경로로 믿지 말고 순수 RTF 변환을 반드시 구현한다.
- **순수 RTF의 본문 이미지**: 캡슐화되지 않은 RTF는 본문 이미지를 첨부가 아니라 RTF 안의 `\pict`로 담을 수 있다. 이미지 추출은 첨부 목록만 보면 놓친다.
- **문자셋**: `ks_c_5601-1987`은 cp949로 디코딩한다. Python 기본 매핑인 euc_kr로는 일부 한글이 깨진다.
- **PST 잠금**: Outlook이 연결한 PST는 바이트 범위 잠금 때문에 복사·읽기가 `0x80070021`로 실패한다. 직접 읽기는 Outlook이 연결하지 않았거나 꺼져 있을 때만 한다.
- **COM**:
  - `CreateObject`로 기동하면 창 없는 모드(`-Embedding`)로 Outlook이 뜬다. 기동 직후 `RPC_E_SERVERCALL_RETRYLATER`가 날 수 있어 재시도가 필요하다.
  - 외부 프로세스 호출은 Outlook 메인 스레드에서 처리되므로 대량 순회는 UI를 느리게 한다. 목록 조회는 `Folder.GetTable`이 `Items`보다 빠르다([문서](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/search-and-filter/enumerating-searching-and-filtering-items-in-a-folder)).
  - [Object Model Guard](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/security-behavior-of-the-outlook-object-model)는 Body, HTMLBody, Recipients 등의 읽기를 보호한다. 백신 상태가 정상이고 정책이 기본값이면 경고가 없지만, 그룹 정책이 "항상 경고"면 팝업이 뜬다([보호 대상 목록](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/protected-properties-and-methods)).
  - 초안 저장: 원본에 `ReplyAll()` → 본문 삽입 → `Save()`. `Reply`와 `Save`는 보호 대상이 아니다.
- **New Outlook**: COM을 지원하지 않는다. 이 앱은 기존(Classic) Outlook을 전제로 한다.

## PoC로 확인할 사항

- 같은 PST 안에서 폴더를 옮길 때 NID가 유지되는지
- 읽음 표시 변경이 마지막 수정 시각을 갱신하는지
- 사내 메일에 Internet-Message-ID가 항상 있는지(샘플 PST에서는 보낸 편지함까지 모두 있었다. 회사 Exchange 메일로 다시 확인한다)
- pypff로 임베디드 msg를 꺼낼 수 있는지(API에 `attachment.sub_items`가 있으나 샘플 PST에 첨부 메일이 없어 미검증)
- 회사 메일의 문자셋(`ks_c_5601-1987`)이 PST에 어떻게 남는지(샘플은 모두 코드 페이지 65001)
- 회사 PC의 그룹 정책에서 COM 읽기 시 보안 경고가 뜨는지

## PoC-1 결과 (2026-11-08, 샘플 PST)

스크립트는 `poc/poc1_pypff.py`다. 대상은 `pst_sample/test_mailbox.pst`로, 받은 편지함 163통과 보낸 편지함 93통이 있고 모두 `IPM.Note`다.

| 확인 항목 | 결과 |
|---|---|
| 읽기 오류 | 256통 모두 오류 없이 읽음 |
| SearchKey | 256통 모두 있음(16바이트). 사본이 없어 중복 키는 0 |
| Internet-Message-ID | 256통 모두 있음. 받은 편지함은 전송 헤더의 Message-ID와 모두 일치. 보낸 편지함은 전송 헤더가 없지만 속성으로 있음 |
| In-Reply-To·References | 192통에 있음. 나머지 64통은 스레드 첫 메일 |
| Conversation Index | 256통 모두 있음. 첫 22바이트 기준 스레드 64개. 길이는 22 + 5의 배수 |
| 스레드 일관성 | In-Reply-To로 부모를 찾은 192통이 모두 부모의 Conversation Index를 앞부분으로 가짐. 그중 2통은 제목(Conversation Topic)이 달라 제목만으로 묶으면 놓친다 |
| 마지막 수정 시각 | 256통 모두 있음 |
| 본문 | HTML 속성 14통, RTF만 있는 메일 242통(HTML 캡슐화 193, 순수 RTF 49), 텍스트 본문(PR_BODY) 0통 |
| RTF 변환 | 캡슐화 193통은 RTFDE로 모두 UTF-8 HTML 추출. 순수 RTF 49통(`\ansicpg949`)은 striprtf + cp949로 모두 한글 텍스트 추출, 깨진 글자 없음 |
| 인용 머리글 | HTML 속성 본문 14통 중 4통에 "보낸 사람:". 캡슐화 HTML 136통에 "보낸 사람:", 147통에 Outlook 인용 구분선(`border-top:solid #E1E1E1`). 순수 RTF 49통 중 40통에 "보낸 사람:" |
| 첨부 | 813개, 모두 일반 첨부(방식 1), 읽기 오류 0. 725개가 Content-ID를 가진 본문 이미지(PNG 561, JPEG 174). 같은 해시가 반복되는 첨부 49종(서명·로고 등 장식 이미지 후보) |
| 순수 RTF의 이미지 | 49통 모두 `\pict` 포함, 그중 34통은 첨부가 없어 이미지가 RTF 안에만 있음 |
| 임베디드 msg | 샘플에 없음(미검증) |
| 스토어 RecordKey | 메시지 스토어에서 16바이트로 읽힘. EntryID 재구성은 PoC-2·3에서 COM으로 확인 |
