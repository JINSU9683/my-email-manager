---
type: Design
title: 데이터 모델
description: 4계층과 사용자 입력의 저장 구조, 메일·사본·스레드·인용·첨부·AI 산출물·작업 표와 원본 파일 보관 방식
status: accepted
last_updated: 2026-12-17
---

# 데이터 모델

메일의 4계층과 메일별 사용자 응답은 `mail.db`와 원본 파일 폴더에 담는다([ADR-0002](adr/0002-four-layer-data.md), [ADR-0006](adr/0006-sqlite-single-store.md)). [ADR-0015](adr/0015-chat-transcript-store.md)에 따라 질문 대화와 평가 결과는 각각 `chat.db`, `eval.db`에 둔다. 사용자 설정은 별도 설정 폴더에서 관리한다([ADR-0010](adr/0010-settings-folder-and-prompt-files.md)). 표 이름과 주요 열만 적는다. 정확한 자료형과 인덱스는 마이그레이션 코드가 기준이다.

## 데이터 폴더

메일 데이터는 저장소(Git)가 아니라 사용자 데이터 폴더에 둔다. 기본 위치는 `%LOCALAPPDATA%\MailManager\`이고 초기 구축에서 바꿀 수 있다.

```
mail.db                 # SQLite(WAL): 메일·색인·메일에 붙은 사용자 응답·처리 상태
chat.db                 # SQLite(WAL): 질문 대화·턴·출처·메시지·문맥·삭제 사건 커서
eval.db                 # SQLite(WAL): 답변·검색 평가 결과와 검색 평가 문항
blobs/ab/abcdef…        # 원본 파일 보관소(SHA-256 이름, 앞 2글자 하위 폴더)
okf/                    # 메일별 Markdown(정규화층, 다시 만들 수 있음)
logs/                   # 앱 로그(메일 본문을 쓰지 않는다). qa-trace/는 질문 탭 상세 기록(기본 켬, 7일·500MB)
run.lock                # 작업 실행권 잠금 파일
```

## 설정 폴더

사용자 설정은 데이터 폴더 밖의 `%APPDATA%\MailManager\config`에 둔다(`MAILMGR_CONFIG_DIR`·`--config-dir`로 변경). 데이터 폴더를 지워도 이 폴더와 Windows 자격 증명 관리자의 키는 남는다([ADR-0010](adr/0010-settings-folder-and-prompt-files.md)).

```
settings.yaml           # core.llm 연결·모델·단계 실행값, app 화면·Office·해석 시간대, 사용자 프로필, 질문 탭 실행 한도
rules.yaml              # triage 소유: 적용 순서·고유 ID·next_id·생성/수정 시각
prompts/<단계>.md        # 사용자 시스템 프롬프트(없으면 패키지 기본값)
prompts/<단계>.retry.md  # 사용자 재시도 프롬프트
.history/<단계>/         # 실제 사용·편집한 프롬프트의 내용 해시별 스냅샷
config.lock             # 메일 DB와 독립적인 짧은 프로세스 간 쓰기 잠금
```

`core/config`는 형식 검사·주석 보존·캐시·원자적 쓰기만 담당한다. 등재 규칙의 의미 검사는 triage 어댑터가 담당한다. 규칙 ID는 삭제 후에도 재사용하지 않으며, 이전 DB의 AUTOINCREMENT 상한도 내보내기에 반영한다. 예전 설정 표·키는 내보내기 이후 읽거나 쓰지 않고 되돌리기용으로 남긴다. 내보내기 완료 표식은 `setting.config.exported_v1`이다. 임베딩 모델·차원, 구축·스케줄 실행 상태와 GPU 측정값은 메일 DB에 남는다.

## 공통 규칙

- **시각**: 모두 UTC ISO 8601 문자열로 저장하고 화면에서 현지 시각으로 바꾼다. DASL 필터가 UTC로 비교하는 것과 맞춘다(PoC-3).
- **식별자**: 내부 키는 정수 자동 증가다. 외부 식별자(SearchKey, EntryID, Message-ID)는 열로 따로 둔다. Outlook 식별자를 내부 키로 쓰지 않는 이유는 폴더 이동만으로 NID·EntryID가 바뀌기 때문이다(PoC-2).
- **규칙 버전**: 정규화층 행에는 만든 규칙의 버전(`normalizer_version`)을 둔다. 규칙이 바뀌면 버전이 낮은 행만 다시 만든다.
- **AI 실행 기록**: AI층 행은 `ai_run_id`로 실행 기록(단계, endpoint, 모델, 프롬프트 버전, 시각)을 가리킨다.
- **소유 모듈**: 각 표는 한 모듈만 쓴다. 아래 표의 "소유" 열이 기준이다.

## 원본 파일 보관소

- 파일 이름은 내용의 SHA-256이다. 같은 내용은 한 번만 저장된다(서명 로고처럼 반복되는 첨부, 같은 메일의 여러 사본).
- 쓰기는 임시 파일에 쓴 뒤 이름 바꾸기로 끝낸다. 한번 쓴 파일은 바꾸지 않는다.
- DB 트랜잭션보다 먼저 파일을 쓴다. 트랜잭션이 실패하면 아무 행도 가리키지 않는 파일이 남는데, 이것은 정리 작업이 지운다. 반대 순서면 행이 없는 파일을 가리킬 수 있어 더 위험하다.
- 무엇을 보관하는가:
  - COM으로 받은 메일: Outlook이 저장한 `.msg` 파일 그대로.
  - PST에서 읽은 메일: `.msg`를 만들 수 없으므로 MAPI 속성 전체를 그대로 옮긴 **속성 묶음**(속성 태그, 자료형, 원래 바이트를 담은 JSON을 gzip으로 압축). 정규화는 두 형식을 같은 내부 표현으로 읽는다.
  - 첨부 파일과 이미지: 원래 바이트.

## 표 목록

### 원본층 (소유: ingestion)

| 표 | 내용 | 주요 열 |
|---|---|---|
| `source` | 메일 원천(PST 파일, Outlook 메일함) | `kind`(pst·outlook), `path`, `store_record_key`, `display_name`, `status`(active·pending_locked·unregistered), `file_size`, `file_mtime`, `last_scan_at` |
| `folder` | 원천 안의 폴더 | `source_id`, `path`, `folder_key`(PST 폴더 NID 또는 Outlook 폴더 EntryID), `watched`, `last_sync_utc` |
| `raw_object` | 보관한 원본 개체 | `blob_hash`, `format`(msg·pst_props), `size`, `captured_at` |
| `mail` | 메일 한 통(사본이 여럿이어도 하나) | `search_key`, `internet_message_id`, `canonical_raw_id`, `subject`, `sender_name`, `sender_address`, `sent_at`, `received_at`, `conversation_index`, `conversation_topic`, `in_reply_to`, `references_header`, `message_class`, `is_restored`, `embedded_in_attachment_id`, `fallback_key`(대체 키), `restored_key`(복원된 메일 식별) |
| `mail_copy` | 사본(메일이 있는 위치) | `mail_id`, `source_id`, `folder_id`, `copy_key`(원천 안 사본 키), `nid`, `entry_id`, `raw_id`, `match_basis`(new·search_key·message_id·fallback), `last_seen_scan`, `last_modified_utc`, `status`(present·removed_from_mailbox·outside_offline_window·source_unregistered), `first_seen_at`, `last_seen_at`, `read`, `flag_status`, `categories` |
| `recipient` | 받는 사람·참조·숨은 참조(숨은 참조는 내가 보낸 메일에만 있다. 질문 도구와 메일 Markdown에 to·cc와 나눠 보인다, 2026-12-14) | `mail_id`, `seq`, `kind`(to·cc·bcc), `name`, `address` |
| `attachment` | 첨부 | `mail_id`, `ordinal`, `filename`, `mime`, `content_id`, `size`, `blob_hash`, `method`(file·embedded_msg·ole), `is_inline` |

- **메일 식별**: SearchKey가 같으면 같은 메일이다. SearchKey가 없거나 다르면 Internet-Message-ID가 같고 보낸 사람·보낸 시각(1분 이내)이 같을 때 같은 메일로 본다. 둘 다 없으면 보낸 사람·보낸 시각·제목·본문 해시로 만든 대체 키를 쓴다. 어떤 근거로 합쳤는지 `mail_copy`에 기록한다.
- **사본 키**: 같은 원천 안에서는 `entry_id`(COM) 또는 `nid`(PST)다. 이동하면 이 값이 바뀌므로, 같은 원천에서 사라진 사본과 새로 나타난 사본의 SearchKey가 같으면 새 사본을 만들지 않고 위치를 고친다.
- **메일함에서 지운 메일**: 사본 `status`만 `removed_from_mailbox`로 바꾼다. 메일 행은 그대로라 계속 검색된다.
- **오프라인 기간 밖 메일**: 캐시 모드 Outlook은 오프라인 유지 기간(회사 PC 3개월) 안의 메일만 로컬에 두고 COM도 그것만 보여 준다. 기간 밖으로 밀려난 메일은 지운 것이 아니므로 `outside_offline_window`로 둔다. 다시 보이면 `present`로 돌린다. 메일 행은 그대로라 계속 검색된다.
- **임베디드 msg**: 첨부 안의 메일도 `mail` 행이 되고 `embedded_in_attachment_id`로 부모 첨부를 가리킨다. 원본 파일은 따로 없고 부모 메일의 속성 묶음 안에 있다. 합성 표본으로만 확인했다(샘플 PST에 없음).
- **이동·사라짐 판단**: 전체 목록을 훑는 수집(PST 적재, 02:00 COM)만 판단한다. 사본마다 마지막으로 본 수집 작업 번호(`last_seen_scan`)를 남기고, 훑기가 끝났을 때 이번에 보지 못한 사본을 `removed_from_mailbox`로 둔다. 단 Outlook 원천에서는 보지 못한 사본의 받은 시각이 이번 훑기에서 그 폴더에 보인 가장 오래된 메일보다 오래됐으면 `outside_offline_window`로 둔다(폴더가 비어 있었으면 보지 못한 사본 모두). PST 원천에는 이 구분이 없다. 같은 원천에서 처음 보는 사본 키가 아직 이번 훑기에서 보지 못한 같은 메일의 사본과 SearchKey가 같으면 이동으로 본다.

### 정규화층 (소유: ingestion, 첨부 텍스트·이미지 정보는 attachments)

| 표 | 내용 | 주요 열 |
|---|---|---|
| `thread` | 스레드 | `conversation_key`(Conversation Index 머리 22바이트 중 GUID 16바이트), `title`, `first_at`, `last_at`, `derived_from_thread_id`, `derived_from_mail_id` |
| `thread_origin` | 메일의 회신 헤더 기준 스레드 | 관리용 소속을 옮겨도 원래 스레드 번호와 전달 부모 메일을 보존. 전달 부모는 다른 대화 키의 파생 스레드에만 둔다(같은 키의 전달은 한 스레드) |
| `thread_merge`·`thread_merge_history` | 병합 판단과 변경 이력 | 원래 번호, 대표 번호, 판단 상태와 근거 종류·변경 시각. 예전 판의 같은 키 전달 기록(`basis='derived'`)은 재정규화로 원래 분류가 합쳐지면 지운다 |
| `merged_restoration` | 병합에서 치환한 복원본 | 이전·대표 메일 번호, 복원 키, 인용 연결과 취소에 필요한 정규화 자료 |
| `thread_member` | 스레드 안 메일의 위치 | `mail_id`, `thread_id`, `parent_mail_id`, `link_basis`(new·conversation_index·in_reply_to·references·root·quote), `depth` |
| `mail_body` | 정규화한 본문 | `mail_id`, `body_source`(html·rtf_html·rtf_text·rtf_pure·plain·none·quote), `new_body_md`, `signature_md`(새 본문 끝에서 서명으로 본 부분, 새 본문에도 그대로 있음), `normalizer_version` |
| `body_block` | 본문을 나눈 조각 | `mail_id`, `seq`, `kind`(new·quote), `text_md`, `quoted_mail_id`, `quote_header`(보낸 사람·날짜·제목 원문), `header_absent`(원본에 머리가 없는 인용: 서명 경계의 머리 없는 인용, 2026-12-06) |
| `body_image` | 본문 안 이미지 위치 | `mail_id`, `seq`(본문 안 순서), `blob_hash`, `origin`(cid·rtf_pict·attachment) |
| `signature_image` | 한 메일에서 서명에만 있는 본문 이미지 집합(수집 마이그레이션 11) | `mail_id`, `blob_hash` 복합 PK. `content_body_image`와 `content_attachment` 뷰가 본문 참조와 해당 CID 첨부 참조를 거른다. |
| `doc_family` | attachments | 문서 계보(같은 문서의 판 묶음, 규칙. 첨부 마이그레이션 4) | `id`, `stem`(뿌리 이름), `ext_group`(doc·xls·ppt 또는 확장자), `name`(최신판 파일 이름) |
| `doc_version` | attachments | 계보의 판 하나(해시 단위) | `blob_hash` PK, `family_id` → `doc_family` ON DELETE CASCADE, `label`(떼어 낸 판 표시), `ordinal`(1부터), `first_mail_id`, `first_sent_at`(대상 메일 안에서 가장 이른 메일), `is_latest` |
| `attachment_text` | 첨부 문서에서 규칙으로 뽑은 텍스트(해시 단위) | `blob_hash`, `status`(done·empty·unsupported·failed·no_text_layer·needs_office·protected), `detected_type`(바이트 판별 유형), `text_md`, `extractor`(python-docx·openpyxl·python-pptx·office-word/excel/powerpoint·pypdfium2·html·text·email·olefile), `extractor_version` |
| `archive` | 연 압축 파일(해시 단위, 첨부 마이그레이션 5, [압축 파일 열기](attachment-filter-archive-design.md)) | `blob_hash` PK, `kind`(형식), `status`(ok·encrypted·partial·too_large·failed), `depth`, `member_count`, `opener_version`(올리면 다시 연다), `created_at` |
| `archive_member` | 압축 안 파일 목록(첨부 마이그레이션 5). 뷰 `content_archive_member`가 첨부마다 `자료.zip/경로` 이름을 붙여 보인다 | `archive_hash` → `archive` ON DELETE CASCADE, `ordinal`(둘이 복합 PK), `path`, `member_hash`(저장한 안 파일의 해시), `size`, `status`(ok·encrypted·too_large·failed·nested·not_selected). `ok`만 추출·해석·내용 색인을 받는다 |
| `image` | 이미지 크기와 장식 여부(해시 단위) | `blob_hash`, `status`(ok·unsupported), `width`, `height`, `is_decorative` |
| `subject_hint` | 제목만 같은 스레드 후보(합치지 않음) | `thread_id`, `candidate_thread_id`, `score` |
| `mail_marker` | 전송 헤더의 자동 발송 표시(등재 판정이 읽음) | `mail_id`, `marker`(`auto-submitted:…`, `precedence:bulk`, `list-id`, `list-unsubscribe` 등) |
| `contact` | 주소록(수집 마이그레이션 8, [주소록 설계](address-book-design.md)). 정규화할 때 갱신 | `id`, `address`(소문자, UNIQUE), `names`(그 주소로 나온 표시 이름 JSON, 자주 쓴 것 먼저 5개) |
| `contact_signature` | 그 주소가 보낸 메일의 자기 서명(서명 글 해시마다 한 줄, 남의 맺음 줄이 든 서명은 뺌) | `address`, `sig_hash`(줄마다 공백을 정리한 서명의 SHA-256), `signature`(원문), `last_at`(마지막으로 쓴 시각), `first_at`(처음 쓴 시각, 수집 마이그레이션 12. 기존 데이터는 메일에서 채우고 못 찾으면 `last_at`), `mail_id` → `mail` ON DELETE CASCADE |

- 스레드 표에는 가지를 따로 저장하지 않는다. `parent_mail_id`로 트리를 만들면 자식이 둘 이상인 지점에서 가지가 나뉜다. 화면과 위키는 이 트리에서 가지를 계산한다.
- 인용 블록이 저장된 메일과 맞으면 `quoted_mail_id`를 채운다. 맞는 메일이 없으면 인용에서 되살린 **복원된 메일**(`mail.is_restored = 1`)을 만들고 그 메일을 가리킨다. 복원된 메일은 원본 개체가 없다.
- 첨부 텍스트와 이미지는 해시 단위라 같은 파일은 한 번만 처리한다. 정규화층 표에는 모델이 만든 값을 넣지 않는다(스캔 PDF를 모델로 읽은 글자는 AI층 `attachment_interpretation`).

### AI층 (소유: 표마다 표시)

| 표 | 소유 | 내용 | 주요 열 |
|---|---|---|---|
| `ai_run` | core.llm | 실행 기록 | `stage`, `endpoint`, `model`, `prompt_version`, `params`(effort·max_tokens), `started_at`, `finished_at`, `input_tokens`, `output_tokens`, `cached_input_tokens`(입력 중 제공자가 캐시에서 읽었다고 알려 준 토큰, 알려 주지 않으면 비움) |
| `triage_result` | triage | 규칙·LLM·상속 판정 | `mail_id`, `state`(indexed·record_only·excluded), `decided_by`(rule·llm·thread_inherit·default), `rule_id`, `confidence`, `reason`, `ai_run_id` |
| `image_text` | interpretation | 이미지 설명(해시 단위, 장식 이미지는 없음) | `blob_hash`, `status`(done·refused·failed), `text_md`(그림 속 글자), `description`(내용), `method`(vlm·ocr), `model`, `ai_run_id`, `attempts` |
| `attachment_interpretation` | interpretation | 첨부 설명(해시 단위) | `blob_hash`, `status`(done·refused·failed), `description`(내용 서너 문장), `scan_text`(스캔 PDF를 모델로 읽은 글자), `model`, `ai_run_id`, `attempts` |
| `scan_reading` | interpretation | 스캔 PDF를 비전 모델로 읽은 중간 결과(해시 단위). 해석 시간대가 끝나 첨부 설명 전에 멈춰도 다음 날 쪽을 다시 읽지 않게 한다 | `blob_hash`, `status`(done·refused·failed), `scan_text`, `model`, `ai_run_id`, `attempts` |
| `mail_interpretation` | interpretation | 메일 요약과 해석 상태(메일 단위) | `mail_id`, `status`(done·failed), `summary`(150자 이내 — 프롬프트 목표 60자 안팎·최대 100자, 검증·저장 상한 150자·잘라내지 않음, 해석 마이그레이션 10. 2026-12-07 첫 시도 실패 154건 전원 100자 초과 반영), `summary_method`(llm·body·record_only), `input_hash`(입력 지문), `model`, `ai_run_id`, `context_mail_id`(회신 대상 메일 번호, 해석 마이그레이션 9. 완전 삭제 시 해당 회신 요약·관계를 같은 트랜잭션에서 삭제) |
| `thread_card` | interpretation | 스레드 카드(P3, 해석 마이그레이션 4) | `thread_id` PK → `thread` ON DELETE CASCADE, `status`(done·failed), `method`(llm·rule), `summary`, `state`(open·resolved·unknown), `state_mail_id`, `state_quote`, `input_hash`, `failed_hash`(다시 만들기에 실패한 입력의 지문), `format`, `mail_count`, `truncated`, `dropped`, `model`, `ai_run_id`, `created_at` |
| `thread_card_mail` | interpretation | 카드의 메일별 한 줄 | `thread_id` → `thread_card` ON DELETE CASCADE, `mail_id`(메일 참조 없음: 삭제 이벤트 때 스레드를 찾으려고), `line`, `role`, `body_hash`, `file_hash`(해석 마이그레이션 8) |
| `thread_card_item` | interpretation | 결정·변경·결과·액션 아이템 후보(형식 판 1) | `thread_id` → `thread_card` ON DELETE CASCADE, `seq`, `kind`, `text`, `owner`, `due`, `mail_id`, `quote`(새 본문에서 확인된 근거 문장), `item_state`, `state_mail_id`, `state_quote` |
| `thread_card_issue` | interpretation | 스레드 카드의 이슈 목록(형식 판 2, 해석 마이그레이션 8, [이슈 카드 설계](thread-card-issues-design.md)) | `thread_id` → `thread_card` ON DELETE CASCADE, `no`, `title`, `status`(open·resolved·deferred·cancelled), `judgment`, `mail_id`, `quote`, `opened_mail_id`, `updated_at` |
| `thread_card_issue_history` | interpretation | 이슈 상태 변경 이력(해석 마이그레이션 8) | `thread_id`, `issue_no` → `thread_card_issue` ON DELETE CASCADE, `seq`, `status`, `reason`, `mail_id`, `quote`, `at` |
| `thread_card_issue_item` | interpretation | 이슈의 결정·할 일·미결/향후·사실 항목(해석 마이그레이션 8) | `thread_id`, `issue_no` → `thread_card_issue` ON DELETE CASCADE, `item_no`, `kind`, `text`, `mail_id`, `quote`, `owner`, `due`, `direction`, `item_state`, `state_mail_id`, `state_quote`, `replaces_issue_no`, `replaces_item_no` |
| `thread_card_issue_link` | interpretation | 관련 이슈 연결(해석 마이그레이션 8) | `thread_id`, `a`, `b`(양쪽 → `thread_card_issue` ON DELETE CASCADE, `a < b`) |
| `signature_fields` | interpretation | 서명 칸(서명 해시 단위, 해석 마이그레이션 7). 없으면 읽는 쪽이 규칙으로 나눈다 | `sig_hash` PK, `org`, `dept`, `title`, `method`(llm·rule), `status`(done·failed), `model`, `ai_run_id`, `prompt_version`, `updated_at` |
| `person_card` | interpretation | 상세 인물 카드(해석 마이그레이션 11, [인물 카드 설계](person-card-design.md)). 기본 카드는 저장하지 않고 요청 때 만든다 | `address` PK, `status`(done·failed), `summary_md`(업무 요약), `covered_mail_id`(어느 메일까지 반영했는지), `input_hash`, `model`, `ai_run_id`, `format`, `hidden`(대상 기준에서 벗어나 숨김), `created_at`, `updated_at` |
| `person_card_role` | interpretation | 스레드마다 그 사람의 역할 한 줄(해석 마이그레이션 11) | `address` → `person_card` ON DELETE CASCADE, `thread_id` → `thread` ON DELETE CASCADE(둘이 복합 PK), `role`, `updated_mail_id` |
| `file_relation` | interpretation | 이미지·첨부와 본문의 관계(메일 × 해시) | `mail_id`, `blob_hash`, `kind`(image·attachment), `seq`, `relation`, `status`(done·failed), `method`(llm·rule. 규칙은 인용 부분에만 있는 이미지, P3 해석 마이그레이션 5) |
| `index_source` | search | 색인한 소유와 입력 지문 | `owner_kind`(mail·attachment·image·이후 thread_summary 등), `owner_key`(메일 번호 또는 파일 해시), `input_hash`, `raw_input_hash`(형태소 분석 전 입력 요약값, 훑기 거르기용), `triage_state`, `embed_model`, `indexed_at` |
| `index_chunk` | search | 색인 단위(글 원문 없음, 위치만) | `owner_kind`, `owner_key`, `seq`, `part`(원천 칸), `start`, `end`(정리된 원천 글 안 위치), `token_count`, `embed_model` |
| `thread_index` | search | 스레드 계층 색인 대상(P3 2b, 검색 마이그레이션 9) | `thread_id` PK, `input_hash`(벡터 텍스트의 SHA-256), `embed_model`, `indexed_at`. 글은 저장하지 않는다 |
| `thread_vec` | search | 스레드 계층 벡터(sqlite-vec `vec0`) | `thread_id`, `embedding float[1024] cosine` |
| `person_index` | search | 주소록 색인 대상(검색 마이그레이션 11) | `id`, `address` UNIQUE, `input_hash`, `embed_model`, `indexed_at`. 키워드 `person_fts`(FTS5 `content=''`, `words`·`grams`), 벡터 `person_vec`(`person_id`, `embedding float[1024] cosine`, 입력은 `이름 · 기관 · 부서 · 직함`) |
| `chunk_vec` | search | 벡터(sqlite-vec `vec0`) | `chunk_id`, `embedding float[1024] cosine`, 메타데이터 열 `owner_kind`, `triage_state` |
| `mail_fts` | search | 키워드 색인(FTS5, Kiwi 토큰, 원문 저장 안 함 `content=''`) | `rowid = fts_doc.docid`, `subject`, `body`, `attachments`, `grams`(제목·본문의 3글자 이상 한글 명사의 2글자 조각), `file_grams`(첨부에만 있는 명사의 조각) |
| `search_keyword_rebuild` | search | 키워드 색인만 다시 채우라는 예약(행 하나). `fts_doc`를 비우면서 남긴다. 다음 색인 실행이 키워드 행이 없는 메일을 채운 뒤 지운다 | `id = 1` |
| `fts_doc` | search | 키워드 행과 메일 연결 | `docid`, `mail_id`, `live` |

- 판정이 바뀌어도 이전 행을 지우지 않고 새 행을 더한다. 메일의 현재 상태는 아래 "현재 등재 상태" 뷰가 고른다.
- 벡터와 키워드 색인도 이 계층의 산출물로 본다(모델로 만들고 다시 만들 수 있다). "검색 색인 처음부터 다시 만들기"는 `index_source`, `index_chunk`, `chunk_vec`, `mail_fts`, `fts_doc`, `search_keyword_rebuild`와 첨부 이름 색인 표, 스레드 계층 색인 표(`thread_index`, `thread_vec`), 주소록 색인 표(`person_index`, `person_fts`, `person_vec`)만 비운다. 색인 표에는 글 원문을 두지 않는다(정본은 정규화층·AI층 표). 만드는 절차는 [검색 색인 생성](search-index-design.md)이다.
- 이미지 텍스트에는 모델이 끝까지 거부하거나("이미지가 없다") 빈 결과를 낸 경우를 `status`로 남긴다(PoC-6). 시도 횟수는 `attempts`.
- AI층 표는 interpretation 모듈 것이다. 6단계에서 attachments가 갖던 `image_text`(크기·장식 포함)·`attachment_summary`는 계층 분리 마이그레이션에서 정규화층 `image`와 AI층 표로 나뉜다([ADR-0009](adr/0009-layered-mail-documents.md)).

### 위키층 (P3 이후)

P0에서는 표를 만들지 않는다. 위키 페이지는 `okf/wiki/` 아래 파일과 근거 메일 링크 표로 설계한다.

### 사용자 입력 (소유: 표마다 표시)

AI층·위키층을 지우고 다시 만들어도 남아야 하는 것들이다.

| 표 | 소유 | 내용 |
|---|---|---|
| `triage_override` | triage | 사용자가 직접 정한 등재 상태(제외함에서 되돌리기, 직접 제외) |
| `thread_card_favorite` | app | 사용자가 스레드 카드 탭에서 즐겨찾기한 스레드 번호. 스레드가 삭제되면 함께 정리 |
| `user_rule` | triage | 이전 판 보존용. 첫 실행 내보내기 뒤 읽기·쓰기를 중단하고 `rules.yaml`을 사용 |
| `sender_rule` | triage | 과거 발신자 규칙 보존용. 마이그레이션에서 `user_rule`로 옮긴 뒤 읽고 쓰지 않음 |
| `decision_request` | triage | 판단 요청(묶는 기준인 보낸 사람 주소, 질문, 기본값, 상태 open·answered·expired, 처음 보여 준 시각, 만료 시각) |
| `decision_request_mail` | triage | 판단 요청에 묶인 메일과 묻게 된 이유 |
| `decision_answer` | triage | 판단 응답(등재·기록 전용·제외·기타, 메모, 규칙으로 저장 여부) |
| `setting` | app | 실행 상태와 기존 보조 설정(키·JSON). 임베딩 모델·차원, 구축·스케줄·GPU 상태, 검색 리랭커. 화면·Office·해석 시간대의 옛 키는 보존만 함 |
| `build` | app | 화면에서 시작한 작업 묶음(initial·pst_add·retry·rebuild_index·rules·정기 실행·quote_reparse)과 상태 |
| `build_step` | app | 빌드의 단계 순서와 각 단계의 작업 번호(`job_id`) |
| `llm_endpoint` | core.llm | 이전 연결 설정 보존용. 내보내기 뒤 `settings.yaml` 사용 |
| `llm_model` | core.llm | 이전 모델 목록 보존용. 내보내기 뒤 `settings.yaml` 사용 |
| `llm_stage`·`llm_stage_history` | core.llm | 이전 단계·프롬프트·이력 보존용. 내보내기 뒤 YAML·Markdown·`.history` 사용 |
| `purge_tombstone` | core.store | 완전 삭제한 메일의 SearchKey·Message-ID |

### 질문 대화 (`chat.db`)

| 표 | 소유 | 내용 |
|---|---|---|
| `qa_conversation` | qa | 질문 대화(제목, 오래된 턴의 요약) |
| `qa_turn` | qa | 질문, 실행 상태, 답변 Markdown, 결과·안내, 실행 과정, 모델 토큰 누적, 문맥 사용량·한도, 실패 원인(`failure` JSON, [실패 코드](agent-qa-design.md#실패-코드)) |
| `qa_citation`·`qa_citation_excerpt`·`qa_citation_mail` | qa | 턴의 출처(메일 또는 조회 조건), 근거 문장, 조회 조건 출처가 보여 줄 메일 |
| `qa_turn_mail` | qa | 턴의 답변·실행 과정이나 본 메일 목록에 남은 메일(완전 삭제 반영용) |
| `qa_message` | qa | 대화와 턴의 사용자·모델·도구 메시지, 보인 메일 번호, 생성 시 연결 종류와 도구 호출 방식 |
| `qa_ledger` | qa | 등록 턴을 포함한 대화의 근거·이미지 장부 |
| `qa_observed_mail` | qa | 턴 종료 시 장부가 기억하는 본 메일 번호 목록. 턴 삭제와 함께 지우고 복원 메일이 대체되면 번호를 다시 잇는다 |
| `qa_skill_read` | qa | 대화에서 읽은 스킬 이름·내용 해시와 순서 |
| `qa_context` | qa | 대화의 최근 메인 측정(모델·입력 토큰·한계·보낸 글자 수·유효 상태) |
| `qa_compaction` | qa | 압축 시각·턴·계기·지시·요약·전후 토큰, 메인/글 방식, 대비책 사유와 자름 표시 |
| `event_cursor` | qa | 마지막으로 반영한 메일 삭제 사건 번호 |

### 평가 (`eval.db`)

| 표 | 소유 | 내용 |
|---|---|---|
| `qa_eval_run` | qa | 답변 평가 결과(숫자만) |
| `search_eval_question` | search | 검색 평가 세트 문항. 질문, 정답 메일 번호, 유형, 출처(sample·user), 활성 여부 |
| `search_eval_run` | search | 검색 평가 실행 결과. 설정 요약, Recall@10, MRR, 유형별 지표, 응답 시간, 추가 지표 |

- `decision_request`는 앱이 만들지만 응답과 묶여 있고 만료 기록이 사용자 경험에 남아야 하므로 사용자 입력 쪽에 둔다.
- **질문 대화**는 에이전트가 만든 답변을 담지만 사용자가 나눈 대화 기록이므로 사용자 입력 쪽에 둔다. AI층·검색 색인을 다시 만들어도 남는다. 이어 묻기에 쓴 원문 조각은 대화의 도구 결과와 장부에 남는다. 근거 문장은 글자로 보관해 색인을 다시 만들어도 유효하다. 파일 사이에는 `mail`로 가는 외래 키를 두지 않는다. 대화·메일 삭제 시 정리는 [질문 탭 문맥 관리](qa-context-management-design.md)에 따른다.
- **완전 삭제 흔적**: 사용자가 완전 삭제한 메일도 PST나 메일함에는 남아 있어 다음 수집에서 다시 들어올 수 있다. 그래서 식별 키만 `purge_tombstone`에 남기고, 수집은 여기 있는 메일을 건너뛴다.

### 질문·평가 DB 분리 마이그레이션

`open_store`가 처음 열 때 새 파일에 스키마를 적용한다. `chat.db`의 qa 1은 대화·턴·출처·삭제 커서, 2는 메시지·장부·스킬, 3은 문맥 내역, 4~5는 압축 방식·대비책 사유·요약 자름, 6은 본 메일 목록을 추가한다. 기존 대화의 본 메일 목록은 빈 상태로 시작한다. `eval.db`의 qa 및 search 평가 스키마는 각 파일의 `schema_migration`으로 관리한다.

`mail.db`에서 대화 표 여섯 개(`qa_conversation`, `qa_turn`, `qa_citation`, `qa_citation_excerpt`, `qa_citation_mail`, `qa_turn_mail`)와 위 평가 표 세 개를 옮긴다. 원본 잠금 아래 행 수를 대조하고 번호 시퀀스와 기존 삭제 커서를 이어받는다. 복사 확인이 끝나면 옛 표와 질문 삭제·교체 트리거(`qa_purge_conversation`, `qa_replace_restored`)를 `mail.db`에서 제거한다. 중단 시 대상 파일의 `mail_split` 표식을 따라 원본에서 다시 채운다. [분리 결정](adr/0015-chat-transcript-store.md)

### 현재 등재 상태

판정은 우선순위가 다른 여러 출처에서 오므로 뷰 `mail_status`로 하나를 고른다.

1. `triage_override`(사용자가 직접 정함)
2. `decision_answer`에서 나온 판정("기타" 제외)
3. `triage_result`의 최신 행(규칙, 스레드 상속, LLM, 기본값)

판단 요청이 열려 있는 동안의 기본값은 `triage_result`에 `default` 행으로 들어가므로 따로 보지 않는다. 뷰는 상태와 함께 출처(user·decision·rule·llm·thread_inherit·default)를 돌려준다. 자세한 규칙은 [등재 판정과 판단 요청](triage-design.md)에 있다.

### 작업과 이벤트 (소유: core.jobs, core.events)

| 표 | 내용 | 주요 열 |
|---|---|---|
| `job` | 작업 | `kind`, `params`, `state`(queued·running·paused·done·failed), `progress_done`, `progress_total`, `created_at`, `started_at`, `finished_at` |
| `job_checkpoint` | 작업 진행 위치 | `job_id`, `cursor`(JSON), `updated_at` |
| `job_failure` | 실패한 항목 | `job_id`, `stage`, `item_ref`, `error`, `attempts`, `last_at`, `resolved` |
| `event` | 이벤트 아웃박스 | `id`(증가), `type`, `payload`(JSON), `created_at` |
| `event_cursor` | 구독자 커서 | `subscriber`, `last_event_id` |
| `schema_migration` | 스키마 버전 | `version`, `applied_at` |

- 처리한 이벤트는 모든 구독자의 커서가 지난 뒤 7일이 지나면 지운다.

## 삭제와 정리

- **제외**: 표에서 지우지 않는다. 등재 상태만 바뀌고, 색인과 메일 Markdown이 이벤트를 받아 정리한다.
- **완전 삭제**: 그 메일의 모든 계층 행, 색인, 메일 Markdown, 다른 메일이 참조하지 않는 원본 파일을 지우고 `purge_tombstone`을 남긴다([보안 정책](../SECURITY.md)). 그 메일을 출처로 쓴 질문 대화도 지운다. 그 메일이 구성원인 스레드의 카드와 그 메일을 회신 대상으로 쓴 메일의 요약([회신 대상을 참고한 요약](attachments-design.md#회신-대상을-참고한-요약-2026-12-07-사용자-결정))도 `mail.purged` 이벤트 기록과 같은 트랜잭션에서 지운다(`event` 표의 `AFTER INSERT` 트리거, 복원된 메일이 실제 메일로 대체될 때도 같다). 질문 러너는 커밋된 `mail.purged`를 읽고 `chat.db`에 반영한다. 복원 메일이 실제 메일로 교체된 경우(`restored_replaced`)는 관련 출처를 대체 번호로 바꾼다. [질문 대화 삭제 반영](agent-qa-design.md#완전-삭제-반영)
- **정리 작업**: 어떤 행도 가리키지 않는 원본 파일과 오래된 이벤트를 주 1회 지운다.

## 대안과 선택 이유

- **PST 메일도 `.msg`로 저장**: 파일 형식이 하나로 통일되지만, `.msg`를 만들려면 Outlook이나 MAPI 쓰기 라이브러리가 필요하다. 쓸 만한 Python 라이브러리가 없고 직접 쓰면 형식 오류 위험이 크다. 속성 묶음은 원래 바이트를 잃지 않으므로 원본층의 조건(그대로 보관, 해시 검증)을 만족한다.
- **메일 Markdown을 DB에만 두기**: 에이전트가 파일을 따라 탐색하는 OKF 방식([메일 Markdown](mail-markdown-design.md))을 쓰려면 파일이 있어야 한다. 파일은 정규화층 산출물로 언제든 다시 만든다.
- **판정을 덮어쓰기**: 표는 단순해지지만, 판정이 왜 바뀌었는지(규칙 변경, 사용자 응답, 모델 교체)를 잃는다. 판정은 적게 바뀌므로 이력을 남겨도 비용이 작다.
- **Outlook EntryID를 메일 키로 쓰기**: 폴더 이동만으로 바뀐다(PoC-2).

## 검증 기준

- 같은 PST를 두 번 적재해도 `mail`, `mail_copy`, 원본 파일 수가 늘지 않는다.
- 같은 메일이 받은 편지함과 PST에 모두 있으면 `mail` 1행, `mail_copy` 2행이다.
- 폴더 이동 뒤 다시 수집하면 `mail_copy` 수는 그대로이고 폴더만 바뀐다.
- "검색 색인 처음부터 다시 만들기" 뒤에도 판정, 판단 응답, 첨부 텍스트, 이미지 텍스트가 남는다.
- 완전 삭제한 메일은 다시 수집해도 돌아오지 않는다.
- "검색 색인 처음부터 다시 만들기"와 AI층 다시 만들기 뒤에도 질문 대화와 출처의 근거 문장이 남고, 완전 삭제한 메일을 출처로 쓴 질문 대화는 남지 않는다.
- 묶음 쓰기 중 실패하면 원본층·정규화층·작업 진행 위치·이벤트가 모두 이전 상태로 남는다(PoC-5).
