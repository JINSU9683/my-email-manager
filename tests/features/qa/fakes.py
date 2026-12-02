"""외부 호출 없이 실제 포트 계약을 따르는 합성 자료와 순차 모델."""

import json
import os
from collections.abc import Mapping
from dataclasses import replace
from threading import Lock

from langchain_core.messages import AIMessage

from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import ToolCall
from mailmgr.features.qa.domain.grep import matching_lines
from mailmgr.features.qa.domain.okf import OkfName, mail_document, safe_okf_path, thread_path
from mailmgr.features.qa.ports import (
    AttachmentFile,
    AttachmentMatches,
    AttemptUsage,
    Candidate,
    ContextConfig,
    Deps,
    GrepHit,
    GrepResult,
    GrepTarget,
    Identity,
    MailRow,
    MailText,
    SearchOutcome,
    SqlResult,
    ThreadMember,
    ThreadStatus,
    TokenUsage,
    UnrepliedCandidate,
    usage_sink,
)

LOCAL_DISABLED = os.environ.get("MAILMGR_TEST_LLM") != "1"

BODY = "납품은 11월 20일로 확정되었습니다. 검수는 그 다음 주에 진행합니다."


def row(mid=1):
    return MailRow(
        mid, 1, f"납품 일정 {mid}", "담당자", "other@x", f"2026-11-{mid:02}Z", "indexed", False, "안내용 요약"
    )


def reply(value):
    if isinstance(value, ToolCall):
        return LlmResult("", 1, "fake", "fake", tool_calls=(value,))
    return LlmResult(json.dumps(value, ensure_ascii=False), 1, "fake", "fake")


def tool(name, /, **args):
    return ToolCall("c1", name, args)


SIGNATURES = "__gemini_function_call_thought_signatures__"


def signed(*calls):
    """표준 도구 호출 응답처럼 공급사 원본 메시지(호출 ID별 생각 서명)를 함께 돌려준다."""
    calls = tuple(replace(c, id=f"g{i}") for i, c in enumerate(calls))
    message = AIMessage(
        content="",
        tool_calls=[dict(name=c.name, args=c.args, id=c.id) for c in calls],
        additional_kwargs={SIGNATURES: {c.id: f"sig-{c.id}" for c in calls}},
        response_metadata={"model_provider": "google_genai"},
    )
    return LlmResult("", 1, "fake", "fake", tool_calls=calls, message=message)


class Coverage:
    """답 점검(qa_coverage) 응답. 값은 JSON으로 보낼 객체, 글(LlmResult), 예외 중 하나다."""

    def __init__(self, value):
        self.value = value


class Route:
    """질문 분류(qa_route) 응답. 값은 JSON으로 보낼 객체, 글(LlmResult), 예외 중 하나다."""

    def __init__(self, value):
        self.value = value


def routed(kind):
    return Route(dict(kind=kind))


def covered(*missing):
    """빠진 항목 이름을 받아 답 점검 응답을 만든다. 없으면 모두 다룬 것이다."""
    parts = [dict(part="다룬 항목", covered=True)]
    parts.extend(dict(part=name, covered=False) for name in missing)
    return Coverage(dict(parts=parts))


class FakeLlm:
    def __init__(self, *responses, input_chars=20000, after_call=None, per_call=None, context_limit=0):
        self.responses = list(responses)
        self.calls = []
        self.limit = input_chars
        self.after_call = after_call
        # 실패 응답을 포함해 호출마다 이만큼 토큰을 쓴 것으로 센다.
        self.per_call = per_call or TokenUsage()
        self.context_limit = context_limit
        self.endpoint_kind = "fake"
        self.tool_mode = "native"
        self.used = TokenUsage()
        # 호출마다 덮어쓴 출력 상한(대화 요약 호출만 준다). calls 튜플은 기존 시험이 넷으로 풀어 쓴다.
        self.output_limits = []

    def usage(self):
        return self.used

    def call(
        self,
        stage,
        messages,
        *,
        tools=None,
        validate=None,
        time_left=None,
        on_delta=None,
        on_thinking=None,
        max_tokens=None,
    ):
        self.calls.append((stage, list(messages), tools, time_left))
        self.output_limits.append(max_tokens)
        if stage == "qa_coverage" and not (self.responses and isinstance(self.responses[0], Coverage)):
            # 답 점검을 따로 정하지 않은 시험은 모든 항목을 다룬 것으로 답한다.
            self.responses.insert(0, Coverage({"parts": []}))
        if stage == "qa_route" and not (self.responses and isinstance(self.responses[0], Route)):
            # 질문 분류를 따로 정하지 않은 시험은 메일 질문으로 답한다(지금 규칙 그대로).
            self.responses.insert(0, Route({"kind": "mail"}))
        assert self.responses, f"예상하지 않은 모델 호출: {stage}"
        self.used += self.per_call
        if self.context_limit > 0 and (sink := usage_sink.get()) is not None:
            sink.append(AttemptUsage(self.per_call, self.context_limit))
        response = self.responses.pop(0)
        if callable(response):
            response = response(messages)
        if isinstance(response, Coverage):
            assert stage == "qa_coverage", f"답 점검 응답을 {stage}가 받았다"
            response = response.value
        if isinstance(response, Route):
            assert stage == "qa_route", f"질문 분류 응답을 {stage}가 받았다"
            response = response.value(messages) if callable(response.value) else response.value
        if isinstance(response, Exception):
            raise response
        result = response if isinstance(response, LlmResult) else reply(response)
        if self.after_call:
            self.after_call()
        if validate and result.status == "done":
            validate(result.text)
        return result

    def input_chars(self, stage, *, body_only=False, ratio=None):
        return self.limit - 500 if body_only else self.limit

    def context_config(self):
        return ContextConfig(f"{self.endpoint_kind}/{self.tool_mode}", self.context_limit, 2048)

    def main_request_overhead(self, tools, *, has_addendum):
        chars = len(package_prompt("qa_main")) + (2 if has_addendum else 0)
        if tools:
            chars += len(json.dumps([tool.native() for tool in tools], ensure_ascii=False))
        return chars, 2048

    def main_message_format(self):
        return self.endpoint_kind, self.tool_mode


class FakeRead:
    def __init__(self):
        self.mails = {1: MailText(row(), (("to", "나", "me@x"),), BODY, ())}
        self.files = {}
        self.docs = {"index.md": "[메일](mail:1)"}
        self.owner = Identity(("me@x",), ("나",))
        self.candidates = []
        self.candidate_calls = []
        self.grep_target_calls = []
        self.okf_read_calls = []
        self.versions = {}
        self.cards = {}

    def identity(self):
        return self.owner

    def count_mails(self, query):
        self.queries = [*getattr(self, "queries", []), query]
        return len(self.mails)

    def list_mails(self, query, *, newest_first=True, limit=20, offset=0):
        self.queries = [*getattr(self, "queries", []), query]
        rows = sorted((m.row for m in self.mails.values()), key=lambda r: r.date or "", reverse=newest_first)
        return rows[offset : offset + limit]

    def mail_ids_matching(self, query):
        self.queries = [*getattr(self, "queries", []), query]
        return frozenset(self.mails)

    def mention_domains(self, tokens, *, exclude=(), limit=5):
        self.mention_calls = [*getattr(self, "mention_calls", []), (list(tokens), tuple(exclude))]
        return getattr(self, "mention", [])[:limit]

    def contacts(self, query, limit, *, exclude=()):
        self.contact_calls = [*getattr(self, "contact_calls", []), (query, limit)]
        skip = {a.lower() for a in exclude}
        records = [r for r in getattr(self, "contact_records", []) if r.address not in skip]
        return records[:limit], len(records)

    def contact(self, address):
        return next((r for r in getattr(self, "contact_records", []) if r.address == address.lower()), None)

    def mails_with_attachment(self, name, *, newest_first=False, limit=20):
        self.attachment_calls = [*getattr(self, "attachment_calls", []), (name, newest_first, limit)]
        rows = sorted((m.row for m in self.mails.values()), key=lambda r: r.date or "", reverse=newest_first)
        return AttachmentMatches(
            tuple((r, ("보고서.docx",)) for r in rows[:limit]),
            getattr(self, "attachment_match", "substring"),
            (
                AttachmentFile(
                    "report", "보고서.docx", min(rows, key=lambda r: r.date or ""), tuple(rows[:limit])
                ),
            )
            if rows[:limit]
            else (),
        )

    def file_versions(self, blob_hash):
        return self.versions.get(blob_hash, ())

    def thread_of(self, mail_id):
        if mail_id not in self.mails:
            return []
        tid = self.mails[mail_id].row.thread_id
        return [m.row for m in self.mails.values() if m.row.thread_id == tid]

    def thread_card(self, thread_id):
        return self.cards.get(thread_id)

    def thread_status(self, mail_id):
        if mail_id not in self.mails:
            return None
        parents = getattr(self, "parents", {})
        rows = sorted(self.thread_of(mail_id), key=lambda r: (r.date or "", r.mail_id))
        members = tuple(
            ThreadMember(r, parents.get(r.mail_id) if parents.get(r.mail_id) in self.mails else None)
            for r in rows
        )
        people = tuple(dict.fromkeys(r.sender_name or "" for r in rows))
        return ThreadStatus(
            members, people, tuple(getattr(self, "related", ())), self.thread_card(rows[0].thread_id)
        )

    def grep_mail(self, text, mail_ids=None, *, limit=100):
        self.grep_calls = [*getattr(self, "grep_calls", []), (text, mail_ids)]
        ids = [m for m in (mail_ids if mail_ids is not None else self.mails) if m in self.mails]
        hits = []
        for mid in sorted(ids, key=lambda m: (self.mails[m].row.date or "", m), reverse=True):
            mail = self.mails[mid]
            hits += [
                GrepHit(mail.row, "mail", "mail_body", None, None, mail.body, x)
                for x in matching_lines(mail.body, text)
            ]
            for f in mail.files:
                content = self.files.get((mid, f.blob_hash)) or ""
                kind = "image" if f.kind == "image" else "attachment"
                part = "image_text" if kind == "image" else "attachment_text"
                hits += [
                    GrepHit(mail.row, kind, part, f.attachment_id, f.blob_hash, content, x, f.name)
                    for x in matching_lines(content, text)
                ]
        return GrepResult(tuple(hits[:limit]), len(hits))

    def grep_targets(self, query, mail_ids=None, scope="all", *, okf_path_matches=None, thread_id=None):
        self.grep_target_calls.append((query, mail_ids, scope))
        ids = [m for m in (mail_ids if mail_ids is not None else self.mails) if m in self.mails]
        for mid in sorted(ids, key=lambda m: (self.mails[m].row.date or "", m), reverse=True):
            mail = self.mails[mid]
            if thread_id is not None and mail.row.thread_id != thread_id:
                continue
            date = (mail.row.date or "")[:10]
            if (okf_path_matches or thread_id is not None) and (
                not (query.date_from or "") <= date <= (query.date_to or "9999-12-31")
                or (
                    query.sender and query.sender.casefold() not in (mail.row.sender_address or "").casefold()
                )
            ):
                continue
            path = self.okf_mail_path(mid) if okf_path_matches else None
            if scope in {"body", "all"} and (not okf_path_matches or okf_path_matches(path)):
                yield GrepTarget(mail.row, "mail", "mail_body", None, None, mail.body, okf_path=path)
            if scope not in {"attachments", "all"}:
                continue
            for n, f in enumerate(mail.files, 1):
                file_path = f"{path[:-3]}.a{n}.md" if path and f.kind == "attachment" and f.has_text else path
                if okf_path_matches and not okf_path_matches(file_path):
                    continue
                if f.kind == "attachment" and f.name:
                    yield GrepTarget(
                        mail.row,
                        "attachment",
                        "file_name",
                        f.attachment_id,
                        f.blob_hash,
                        f"첨부 파일 이름: {f.name}",
                        f.name,
                        file_path,
                    )
                content = self.files.get((mid, f.blob_hash))
                if content:
                    kind = "image" if f.kind == "image" else "attachment"
                    part = "image_text" if kind == "image" else "attachment_text"
                    yield GrepTarget(
                        mail.row, kind, part, f.attachment_id, f.blob_hash, content, f.name, file_path
                    )

    def sql_search(self, sql, *, limit=50):
        self.sql_calls = [*getattr(self, "sql_calls", []), sql]
        return getattr(self, "sql_result", SqlResult(("mail_id", "subject"), ((1, "납품"),), 1))

    def unreplied_candidates(self, *, days=30, limit=60):
        self.candidate_calls.append((days, limit))
        return sorted(self.candidates, key=lambda c: c.row.date or "", reverse=True)[:limit]

    def mail_text(self, mail_id):
        return self.mails.get(mail_id)

    def file_text(self, mail_id, blob_hash):
        mail = self.mails.get(mail_id)
        if mail and any(f.blob_hash == blob_hash for f in mail.files):
            return self.files.get((mail_id, blob_hash))
        return None

    def content_images(self, mail_id):
        mail = self.mails.get(mail_id)
        return [f for f in mail.files if f.kind == "image"] if mail else []

    def image_png(self, mail_id, blob_hash):
        self.png_calls = [*getattr(self, "png_calls", []), (mail_id, blob_hash)]
        if any(f.blob_hash == blob_hash for f in self.content_images(mail_id)):
            return b"\x89PNG" + blob_hash.encode()
        return None

    def okf_read(self, path):
        self.okf_read_calls.append(path)
        return self.docs.get(path)

    def okf_names(self, *, include_virtual=False):
        if hasattr(self, "names"):
            return self.names
        names = [
            OkfName(
                self.okf_mail_path(m.row.mail_id),
                "mail",
                m.row.subject,
                m.row.date,
                m.row.mail_id,
                thread_path(m.row.thread_id),
            )
            for m in self.mails.values()
        ]
        if include_virtual:
            names.extend(
                OkfName(path, "navigation", "", None) for path in self.docs if mail_document(path) is None
            )
        return names

    def okf_mail_path(self, mail_id, blob_hash=None):
        mail = self.mails.get(mail_id)
        if mail is None:
            return None
        path = f"mails/{(mail.row.date or '2026-11')[:7]}/m-{mail_id:06d}.md"
        if blob_hash is not None:
            for n, ref in enumerate(mail.files, 1):
                if ref.blob_hash == blob_hash and ref.kind == "attachment" and ref.has_text:
                    return f"{path[:-3]}.a{n}.md"
        return path

    def okf_source(self, path):
        safe = safe_okf_path(path)
        document = mail_document(safe) if safe is not None else None
        if document is None:
            return None
        mid, number = document
        canonical = self.okf_mail_path(mid)
        if canonical is None:
            return None
        if number is None:
            return mid, None
        if f"{canonical[:-3]}.a{number}.md" in self.docs and number <= len(self.mails[mid].files):
            return mid, self.mails[mid].files[number - 1].blob_hash
        return None

    def rows(self, mail_ids):
        return [self.mails[mid].row for mid in mail_ids if mid in self.mails]

    def mailbox_filter(self, query):
        return {}

    def mail_details(self, mail_ids):
        self.detail_calls = [*getattr(self, "detail_calls", []), list(mail_ids)]
        details = getattr(self, "details", {})
        return {mid: details[mid] for mid in mail_ids if mid in details}

    def group_mails(self, query, by):
        self.queries = [*getattr(self, "queries", []), query]
        self.group_calls = [*getattr(self, "group_calls", []), by]
        return list(getattr(self, "groups", []))


class FakeSearch:
    def __init__(self, read, outcomes=None):
        self.read = read
        self.calls = []
        self.neighbors = ()
        self.outcomes = (
            list(outcomes)
            if outcomes is not None
            else [
                SearchOutcome((Candidate(read.mails[1].row, "mail", "mail_body", None, None, BODY),), False)
            ]
        )

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return self.outcomes.pop(0)

    def similar_threads(self, thread_id, *, exclude, limit):
        return tuple(
            thread
            for thread in self.neighbors
            if thread.thread_id != thread_id
            and thread.thread_id not in exclude
            and thread.last.mail_id in self.read.mails
        )[:limit]


def without_route(calls):
    """질문 분류(qa_route) 호출을 뺀 모델 호출. 분류는 근거 없는 제출을 처음 볼 때 한 번 끼어든다."""
    return [call for call in calls if call[0] != "qa_route"]


def setup(*responses, outcomes=None, **kwargs):
    read = FakeRead()
    return Deps(read, FakeSearch(read, outcomes), FakeLlm(*responses, **kwargs))


class RoutedLlm(FakeLlm):
    """단계와 요청 문구로 스레드마다 독립적인 응답 큐를 고른다."""

    def __init__(self, routes: Mapping[str, list], fallback: list):
        super().__init__()
        self.routes = {key: list(responses) for key, responses in routes.items()}
        self.fallback = list(fallback)
        self.lock = Lock()

    def call(
        self,
        stage,
        messages,
        *,
        tools=None,
        validate=None,
        time_left=None,
        on_delta=None,
        on_thinking=None,
        max_tokens=None,
    ):
        request = next(
            (
                line.split(": ", 1)[1]
                for message in messages
                for line in message.text.splitlines()
                if line.startswith(("질문: ", "question: ", "요청: "))
            ),
            "",
        )
        with self.lock:
            queue = self.routes.get(f"{stage}:{request}", self.routes.get(stage, self.fallback))
            self.calls.append((stage, list(messages), tools, time_left))
            if stage == "qa_coverage" and not (queue and isinstance(queue[0], Coverage)):
                response = Coverage({"parts": []})
            elif stage == "qa_route" and not (queue and isinstance(queue[0], Route)):
                response = Route({"kind": "mail"})
            else:
                assert queue, f"예상하지 않은 모델 호출: {stage} {request}"
                response = queue.pop(0)
        # 응답을 만들 때 대기하거나 예외가 나도 다른 요청의 큐는 잠그지 않는다.
        return FakeLlm(response).call(
            stage,
            messages,
            tools=tools,
            validate=validate,
            time_left=time_left,
            on_delta=on_delta,
            on_thinking=on_thinking,
        )


class RoutedSearch(FakeSearch):
    def __init__(self, outcomes: Mapping[str, SearchOutcome]):
        super().__init__(FakeRead(), ())
        self.routes = dict(outcomes)
        self.lock = Lock()

    def search(self, query, **kwargs):
        with self.lock:
            self.calls.append((query, kwargs))
        return self.routes[query]


def candidates(read, count):
    read.candidates = [
        UnrepliedCandidate(replace(row(n), date=f"2026-11-{n:02}"), BODY) for n in range(1, count + 1)
    ]


class LocalLlm:
    """옵트인 시험 전용. 임시 설정의 Ollama 게이트웨이만 사용한다."""

    def __init__(self, tmp_path):
        from mailmgr.core.config import ConfigStore
        from mailmgr.core.llm import LlmGateway, MemoryCredentialStore

        self.gateway = LlmGateway(
            MemoryCredentialStore(), tmp_path / "logs", config=ConfigStore(tmp_path / "config")
        )

    def call(
        self,
        stage,
        messages,
        *,
        tools=None,
        validate=None,
        time_left=None,
        on_delta=None,
        on_thinking=None,
        max_tokens=None,
    ):
        from mailmgr.core.llm.config import DataClass

        detached = self.gateway.prepare(
            stage, messages, DataClass.COMPANY_MAIL, validate=validate, wait_limit=time_left, tools=tools
        ).run_detached()
        if detached.error:
            raise detached.error
        assert detached.result is not None
        return detached.result

    def input_chars(self, stage, *, body_only=False, ratio=None):
        from mailmgr.core.llm.config import load_stage

        limit = self.gateway.input_chars(stage)
        if body_only:
            return limit - len(load_stage(self.gateway.config, stage).system_prompt or "")
        return limit

    def usage(self):
        return TokenUsage()

    def main_request_overhead(self, tools, *, has_addendum):
        from mailmgr.core.llm.config import load_stage

        stage = load_stage(self.gateway.config, "qa_main")
        chars = len(stage.system_prompt or "")
        if tools:
            chars += len(json.dumps([tool.native() for tool in tools], ensure_ascii=False))
        return chars, stage.max_tokens


def local_deps(tmp_path):
    read = FakeRead()
    return Deps(read, FakeSearch(read), LocalLlm(tmp_path))
