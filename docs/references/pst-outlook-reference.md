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
| olefile | COM으로 저장한 `.msg`(복합 문서)의 속성 스트림 읽기 | BSD-2-Clause | [PyPI](https://pypi.org/project/olefile/) |
| extract-msg | 본문 처리 로직 참고용(GPL이라 직접 의존하지 않음) | GPL | [PyPI](https://pypi.org/project/extract-msg/) |

## 핵심 사실

- **pypff**: Windows 휠이 제공되어 빌드 없이 설치된다(Python 3.12, 버전 20260926 확인). 레코드셋으로 모든 MAPI 속성에 접근할 수 있다. 첨부 안의 메일(임베디드 msg)을 꺼내는 헬퍼는 없어 직접 탐색해야 한다.
  - 경로는 절대 경로로 넘긴다. 내부에서 `\\?\` 접두 경로를 쓰므로 `/`가 섞인 상대 경로는 열지 못한다.
  - `message.rtf_body`는 이미 압축을 푼 RTF를 돌려준다. 레코드셋의 PR_RTF_COMPRESSED(0x1009) 원값은 compressed_rtf로 풀어야 한다.
  - 메일 항목의 식별자(`identifier`)가 NID다. 스토어 RecordKey는 `file.message_store`의 레코드셋(0x0FF9)에 있고, 메일 항목 자체에는 없다.
- **식별자**([MS-PST ENTRYID](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-pst/9378e8b9-7b6a-45bf-a51a-f21daf24d9ce)): PST의 EntryID는 플래그 4바이트 + 스토어 RecordKey 16바이트 + NID 4바이트다. 파서가 얻은 NID로 EntryID를 다시 만들어 COM `GetItemFromID`로 원본을 찾을 수 있다.
- **사본 판별**: [PidTagSearchKey](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtagsearchkey-canonical-property)는 복사해도 바뀌지 않으므로 폴더·PST 간 사본을 묶는 키로 쓴다. Internet-Message-ID는 있을 때 보조 키로 쓴다.
- **변경 감지**: [PidTagLastModificationTime](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/pidtaglastmodificationtime-canonical-property)은 항목을 저장할 때 갱신된다. 다만 PoC-2에서 폴더 이동과 읽음 표시 변경은 이 시각을 바꾸지 않았다. 따라서 수정 시각만으로 증분을 잡으면 이동·삭제·읽음 변경을 놓친다. 폴더별 EntryID 목록을 이전 목록과 비교해 이동·삭제를 감지하고, 메일 식별은 NID가 아니라 SearchKey로 한다.
- **스레드**: [Conversation Index](https://learn.microsoft.com/en-us/office/client-developer/outlook/mapi/tracking-conversations)를 1차 키, 메일 헤더(In-Reply-To, References)를 2차 키로 쓴다.
- **본문 처리 순서**: HTML 본문 → 압축 RTF를 풀어 RTFDE로 캡슐화된 HTML·텍스트 추출 → 순수 RTF면 striprtf(`encoding="cp949"`)로 텍스트 변환 → 텍스트 본문. PST에는 텍스트 본문(PR_BODY)이 아예 없을 수 있으므로, 텍스트 본문을 마지막 대체 경로로 믿지 말고 순수 RTF 변환을 반드시 구현한다.
- **순수 RTF의 본문 이미지**: 캡슐화되지 않은 RTF는 본문 이미지를 첨부가 아니라 RTF 안의 `\pict`로 담을 수 있다. 이미지 추출은 첨부 목록만 보면 놓친다.
- **문자셋**: `ks_c_5601-1987`은 cp949로 디코딩한다. Python 기본 매핑인 euc_kr로는 일부 한글이 깨진다.
- **PST 잠금**: Outlook이 연결한 PST는 바이트 범위 잠금 때문에 복사·읽기가 `0x80070021`로 실패한다. 직접 읽기는 Outlook이 연결하지 않았거나 꺼져 있을 때만 한다.
- **COM**:
  - `CreateObject`로 기동하면 창 없는 모드(`-Embedding`)로 Outlook이 뜬다. 기동 직후 `RPC_E_SERVERCALL_RETRYLATER`가 날 수 있어 재시도가 필요하다. pywin32 동적 디스패치에서는 기동 직후 `GetNamespace`가 `AttributeError`로 실패하기도 하므로 이것도 재시도 대상에 넣는다(PoC-3).
  - `GetTable` 필터의 날짜: DASL(`@SQL=`) 비교는 **UTC** 기준이다. 현지 시각을 넣으면 한국에서는 9시간 어긋나 결과가 비었다. JET(`[LastModificationTime] > '...'`)은 현지 시각이지만 분 단위다. 증분 조회는 DASL에 UTC 초 단위 시각을 쓴다.
  - 외부 프로세스 호출은 Outlook 메인 스레드에서 처리되므로 대량 순회는 UI를 느리게 한다. 목록 조회는 `Folder.GetTable`이 `Items`보다 빠르다([문서](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/search-and-filter/enumerating-searching-and-filtering-items-in-a-folder)).
  - [Object Model Guard](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/security-behavior-of-the-outlook-object-model)는 Body, HTMLBody, Recipients 등의 읽기를 보호한다. 백신 상태가 정상이고 정책이 기본값이면 경고가 없지만, 그룹 정책이 "항상 경고"면 팝업이 뜬다([보호 대상 목록](https://learn.microsoft.com/en-us/office/vba/outlook/how-to/security/protected-properties-and-methods)).
  - 초안 저장: 원본에 `ReplyAll()` → 본문 삽입 → `Save()`. `Reply`와 `Save`는 보호 대상이 아니다.
- **New Outlook**: COM을 지원하지 않는다. 이 앱은 기존(Classic) Outlook을 전제로 한다.

## PoC로 확인할 사항

- 회사 Exchange 메일함(OST)에서 폴더 이동 시 EntryID와 수정 시각이 어떻게 바뀌는지(PoC-2는 PST만 확인)
- 사내 메일에 Internet-Message-ID가 항상 있는지(샘플 PST에서는 보낸 편지함까지 모두 있었다. 회사 Exchange 메일로 다시 확인한다)
- pypff로 임베디드 msg를 꺼낼 수 있는지(API에 `attachment.sub_items`가 있으나 샘플 PST에 첨부 메일이 없어 미검증)
- 회사 메일의 문자셋(`ks_c_5601-1987`)이 PST에 어떻게 남는지(샘플은 모두 코드 페이지 65001)
- 회사 PC의 그룹 정책에서 COM 읽기 시 보안 경고가 뜨는지

## PoC-1 결과 (2026-11-08, 샘플 PST)

스크립트는 `poc/poc1_pypff.py`다. 대상은 당시 샘플 `pst_sample/test_mailbox.pst`(지금은 `pst_sample/legacy/test_mailbox_legacy.pst`)로, 받은 편지함 163통과 보낸 편지함 93통이 있고 모두 `IPM.Note`다.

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
| 첨부 | 813개, 모두 일반 첨부(방식 1), 읽기 오류 0. 725개가 Content-ID를 가진 본문 이미지(PNG 561, JPEG 174). 같은 해시가 반복되는 첨부 49종. PoC-6에서 보니 반복 이미지 대부분은 회신이 다시 담은 내용 이미지였고, 장식 이미지는 작은 서명 로고뿐이었다 |
| 순수 RTF의 이미지 | 49통 모두 `\pict` 포함, 그중 34통은 첨부가 없어 이미지가 RTF 안에만 있음 |
| 임베디드 msg | 샘플에 없음(미검증) |
| 스토어 RecordKey | 메시지 스토어에서 16바이트로 읽힘. EntryID 재구성은 PoC-2에서 확인 |

## PoC-2 결과 (2026-11-08, 샘플 PST 복사본)

스크립트는 `poc/poc2_identity.py`다. 샘플 PST를 임시 폴더에 복사하고, 복사본을 이 PC의 Outlook(Classic, 16.0)에 COM으로 잠시 연결해 조작했다. 그 뒤 연결을 해제하고 pypff로 다시 읽어 조작 전과 비교했다. 메일은 SearchKey로 맞춰 비교했다.

| 조작 | NID | 마지막 수정 시각 | 그 밖의 변화 |
|---|---|---|---|
| 같은 PST 안 다른 폴더로 이동(`Move`) | **바뀜**(새 항목이 됨) | 그대로 | 생성·수신·제출 시각, 플래그, SearchKey 모두 그대로 |
| 읽음 표시 변경(저장 안 함) | 그대로 | **그대로** | 메시지 플래그(PR_MESSAGE_FLAGS)의 읽음 비트만 바뀜 |
| 읽음 표시 변경 후 `Save` | 그대로 | **그대로** | 읽음 비트만 바뀜 |
| 후속 조치 플래그 설정 후 `Save` | 그대로 | 바뀜 | |
| 조작하지 않은 메일 252통 | 그대로 | 그대로 | |

- **EntryID 재구성**: 플래그 0 + 스토어 RecordKey + NID(리틀 엔디언)로 만든 EntryID가 COM의 EntryID와 5통 모두 같았고, `GetItemFromID`로 같은 메일(제목 일치)을 찾았다. 이동한 메일의 새 EntryID도 새 NID로 만든 값과 같았다.
- **운영 동작**(PoC-3에서 더 자세히 측정): `CreateObject`로 기동한 Outlook은 창 없이 떴고, 보안 경고 없이 `AddStore`·`Move`·`Save`·`RemoveStore`가 동작했다. 열린 창이 없을 때 `Quit`로 종료했다. 연결 해제 뒤 PST 잠금이 풀리기까지 약 7초가 걸렸다.

## PoC-3 결과 (2026-11-08, 샘플 PST 복사본)

스크립트는 `poc/poc3_com.py`다. 이 PC는 Windows Defender가 켜져 있고 최신이며, Outlook 보안 그룹 정책은 없다. 샘플 PST 복사본만 Outlook에 연결해 측정했고 개인 메일함은 조회하지 않았다.

| 확인 항목 | 결과 |
|---|---|
| 창 없는 기동 | Outlook이 꺼진 상태에서 약 1.9초 만에 MAPI 사용 가능. 열린 창(Explorer) 0개 |
| 기동 직후 오류 | 첫 시도에서 `GetNamespace`가 `AttributeError`로 실패한 적이 있어 재시도를 넣었다 |
| 종료 | 시작할 때 꺼져 있었고 창이 없으면 `Quit`. 종료 뒤 프로세스가 남지 않았고, PST 잠금은 약 7초 뒤 풀렸다 |
| `GetTable` 전체 목록 | 256행(EntryID, SearchKey, Message-ID, 수정 시각)에 0.42초, 행당 약 1.7ms. SearchKey·Message-ID 모두 읽힘. 5만 통이면 단순 비례로 약 1~2분으로 추정(미측정) |
| 증분 조회 | 기준 시각 뒤 저장한 1통만 정확히 나옴(DASL+UTC, JET+현지 시각). DASL+현지 시각은 0건 |
| 보호 대상 읽기 | `Body`, `HTMLBody`, `SenderEmailAddress`, `Recipients`, `PropertyAccessor`(전송 헤더) 모두 경고 없이 읽힘 |
| `.msg` 저장(`SaveAs`, Unicode MSG) | 경고 없이 저장. 저장한 파일을 olefile로 열어 SearchKey·Message-ID가 목록 조회 값과 같고, 압축 RTF·Conversation Index·첨부 3개가 들어 있음을 확인 |

- `.msg` 읽기는 GPL인 extract-msg 없이 olefile(BSD)로 속성 스트림(`__substg1.0_XXXXYYYY`)을 직접 읽으면 된다. 압축 RTF 이후 처리는 PST와 같다.
- 보안 경고 여부는 이 PC 기준이다. 회사 PC의 그룹 정책·백신 상태에서는 다시 확인한다.

## 4단계 구현 중 확인한 사실 (2026-11-08)

- pypff에는 NID로 항목을 꺼내는 기능이 없다. (폴더 NID, 순번)으로 찾아간다.
- 샘플 PST의 PR_SUBJECT 일부가 `\x01` + 접두 길이 문자로 시작한다. 그대로 쓰면 제목 비교가 어긋난다.
- 받는 사람은 `message.recipients`의 레코드셋 하나가 한 명이다(PR_RECIPIENT_TYPE, PR_DISPLAY_NAME, PR_SMTP_ADDRESS).
- 첨부 레코드셋에 첨부 바이트(PR_ATTACH_DATA_BIN)가 들어 있다. 속성 묶음에서는 빼고 원본 파일 보관소에 따로 둔다.
- 실제 Outlook 시험(`tests/features/ingestion/test_outlook_live.py`, `MAILMGR_TEST_OUTLOOK=1`): 옛 샘플 PST 사본을 붙인 받은 편지함 163통을 GetTable 전체 목록과 `SaveAs(.msg)`로 오류 없이 받았다. 같은 메일을 PST로 다시 읽으면 메일은 256통 그대로이고 163통이 사본 2개로 합쳐졌다.
- COM `.msg`는 PST와 RTF가 조금 다르다. 1통에서 RTFDE가 cp949 디코딩 오류를 냈고(관대한 디코딩으로 해결), 번호 목록이 `1. 1.`처럼 두 번 나왔다(HTML 정리에서 해결). 고친 뒤 COM 163통 + PST 93통 데이터를 다시 정규화해 오류 0건, 회신 192통 모두 부모를 찾음을 확인했다.
- 첫 시험 때는 같은 PC의 다른 작업이 같은 Outlook 프로필을 쓰고 있었고, 그 시간대에 Outlook 비정상 종료(combase.dll) 기록이 두 번 있었다. Outlook을 혼자 쓰는 상태에서 새 샘플로 다시 시험했다: 받은 편지함 201통을 약 5초에 받았고, `.msg` 본문으로 정규화한 결과도 ground truth와 맞았다. 시험이 띄운 Outlook은 끝난 뒤 종료됐고 비정상 종료 기록은 없었다.

## 샘플 배포본 2026-11-08_v1.0.0

`pst_sample/2026-11-08_v1.0.0/`(Git 추적 제외)에 PST, 메일별 ground truth, QA 96개, 원본 EML·RTF·첨부가 있다. 테스트가 이 판을 쓴다(`tests/features/ingestion/conftest.py`). 판이 바뀌면 새 날짜·버전 폴더가 생긴다.

| 항목 | 내용 |
|---|---|
| 메일 | 296통(받은 편지함 201, 보낸 편지함 95), 정답 스레드 93개 |
| 저장된 본문 | 캡슐화 HTML RTF 216, 순수 RTF 50, HTML 20, 텍스트만 10 |
| 첨부 | docx·xlsx·pdf·html·이미지와, 파일로 붙은 `.msg` 2·`.eml` 2(첨부 방식 1) |
| Conversation Index | 다른 대화로 보이는 첫 메일들이 머리 GUID를 같이 쓴다(C05 3통, S12 2통, 시각만 다름). 정답은 한 스레드다. 옛 샘플에도 같은 경우가 2쌍 있어 대화 키를 GUID로 바꿨다 |
| 순수 RTF | 링크가 `HYPERLINK` 필드다. striprtf는 필드 명령의 URL을 본문에 남기므로 필드 명령을 빼고 읽는다. 목록 표시는 `•<탭>`, `1.<탭>`이다 |
| 원본 없는 전달 | 6통이 메일함에 없는 메일을 전달한다. 복원된 메일이 생긴다 |
