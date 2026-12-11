import json
from dataclasses import replace

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.llm.gateway import LlmResult, LlmUnavailable
from mailmgr.core.store import Store
from mailmgr.features.qa import semantic_search
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, MailQuery, SearchOutcome
from mailmgr.features.qa.tools import Executor
from mailmgr.features.search.query import SearchService

from ..search.conftest import FakeEmbedding, add_mail, indexer, run_index
from ..search.test_quote_chunks import add_quote
from ..search.test_thread_index import add_card
from .conftest import add_mail as add_qa_mail
from .fakes import BODY, LOCAL_DISABLED, local_deps, setup, tool

GOOD = {
    "quotes": [{"source": 1, "quote": "납품은 11월 20일로 확정되었습니다."}],
    "new_query": "",
}
EMPTY = {"quotes": [], "new_query": "납품 일정"}


def find(deps, ledger=None, **kwargs):
    return semantic_search.semantic_search(
        "납품일?",
        deps=deps,
        ledger=ledger if ledger is not None else Ledger(),
        budget=Budget(),
        check_cancel=lambda: None,
        **kwargs,
    )


def test_relevant_candidates_become_evidence():
    deps, ledger = setup(GOOD), Ledger()
    result = find(deps, ledger)
    assert result.evidence == (1,) and ledger.get(1).text == "납품은 11월 20일로 확정되었습니다."
    assert ledger.research_used == 0
    query, args = deps.search.calls[0]
    assert query == "납품일?" and args["limit"] == 8 and args["ready_wait"] == 15
    assert args["in_attachments"] is False and args["evidence_chunks"] == 3
    assert [c[0] for c in deps.llm.calls] == ["qa_semantic_search"]


def test_find_evidence_output_has_no_thread_candidates(qa_store: Store) -> None:
    with qa_store.batch() as conn:
        add_mail(conn, 1, body=BODY)
        add_mail(conn, 2, "record_only", body="별도 건의 검수 결과입니다.")
        add_card(conn, 20, (2,))
    embedding = FakeEmbedding()
    run_index(indexer(qa_store, embedding)[0])
    read = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config)
    search = QaSearch(qa_store.writer, SearchService(embedding), read)
    deps = replace(setup(GOOD), read=read, search=search)
    ledger = Ledger()

    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("semantic_search", query="납품"))
    assert "history" not in executor.steps[0]

    assert "납품은 11월 20일로 확정되었습니다." in text
    assert "다른 스레드 후보:" not in text
    assert ledger.numbers == {1}
    assert ledger.get(1).kind == "passage"


@pytest.mark.parametrize(
    "args, expected",
    [
        ({"sender": "me"}, {1}),
        ({"recipient": "me"}, {2, 3}),
        ({"to": "!me"}, {1, 3}),
        ({"recipient": "me", "to": "!me"}, {3}),
    ],
)
def test_sender_filter_uses_list_mails_rules(qa_store, args, expected):
    with qa_store.batch() as conn:
        add_qa_mail(conn, 1, sender="me@x", to=("a@x",), body=BODY)
        add_qa_mail(conn, 2, sender="b@x", to=("me@x",), body=BODY)
        add_qa_mail(conn, 3, sender="c@x", to=("a@x",), cc=("me@x",), body=BODY)
        add_qa_mail(conn, 4, sender="c@x", state="excluded", body=BODY)
    embedding = FakeEmbedding()
    run_index(indexer(qa_store, embedding)[0])
    read = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config)
    deps = replace(setup(), read=read, search=QaSearch(qa_store.writer, SearchService(embedding), read))
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None, evidence_mode="direct")
    text = executor.execute(tool("semantic_search", query="납품", **args))

    assert BODY in text
    assert ledger.mail_ids == expected
    assert {row.mail_id for row in read.list_mails(MailQuery(**args))} == expected
    assert len(ledger.searched) == 1


def test_negated_sender_prefilter_keeps_restored_mail_by_carrier(qa_store):
    body = "극저온센서 납품일은 11월 20일로 확정되었습니다."
    with qa_store.batch() as conn:
        add_qa_mail(conn, 1, sender="me@x", body=body)
        for mid in range(2, 17):
            add_qa_mail(conn, mid, body="일반 전달 메일")
        add_qa_mail(conn, 17, sender="me@x", body=body, restored=True)
        add_quote(conn, 2, 17, text=body)
    embedding = FakeEmbedding()
    run_index(indexer(qa_store, embedding)[0])
    read = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config)
    deps = replace(setup(), read=read, search=QaSearch(qa_store.writer, SearchService(embedding), read))
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None, evidence_mode="direct")
    executor.execute(tool("semantic_search", query="극저온센서", sender="!me"))

    assert {r.mail_id for r in read.list_mails(MailQuery(sender="!me"))} == set(range(2, 17))
    assert 17 in ledger.mail_ids and 1 not in ledger.mail_ids
    assert len(ledger.searched) == 1


@pytest.mark.parametrize("mode", ["grader", "direct"])
@pytest.mark.parametrize("person_arg", ["sender", "recipient", "to"])
def test_me_unknown_relaxes(qa_store, mode, person_arg):
    save_profile(qa_store.config, Profile((), ()))
    add_qa_mail(qa_store.writer, 1, body=BODY)
    read = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config)
    deps = replace(setup(GOOD), read=read)
    ledger = Ledger()
    args = {person_arg: "me"}
    assert read.list_mails(MailQuery(**args)) == []
    assert read.mail_ids_matching(MailQuery(**{person_arg: "!me"})) == {1}

    result = find(deps, ledger, evidence_mode=mode, history=True, **args)

    assert result.evidence == (1,)
    assert len(deps.search.calls) == 1
    args = deps.search.calls[0][1]
    assert args["mail_ids"] is None and args["in_attachments"] is True
    conditions = [event["conditions"] for event in result.history if "search" in event]
    assert conditions == ledger.searched
    assert (conditions[0][person_arg], conditions[0]["in_attachments"]) == ("me", False)
    assert conditions[1].get(person_arg) is None and conditions[1]["in_attachments"] is True


@pytest.mark.parametrize("mode", ["grader", "direct"])
def test_relax_turns_on_attachments_without_other_filters(mode):
    hit = setup().search.outcomes[0]
    deps = setup({"quotes": []}, GOOD, outcomes=[SearchOutcome((), False), hit])
    ledger = Ledger()
    result = find(deps, ledger, evidence_mode=mode, history=True)

    assert result.evidence == (1,)
    assert [args["in_attachments"] for _, args in deps.search.calls] == [False, True]
    assert [c["in_attachments"] for c in ledger.searched] == [False, True]
    assert [e["strategy"] for e in result.history if "strategy" in e] == ["relax"]


def test_quote_not_in_passage_dropped_and_candidate_irrelevant():
    bad = {"quotes": [{"source": 1, "quote": "납품은 11월 21일로 확정되었습니다."}]}
    deps, ledger = setup(bad, {"quotes": []}), Ledger()
    result = find(deps, ledger, explore_fallback=False, in_attachments=True)
    assert result.evidence == () and ledger.numbers == frozenset()


def test_no_relevant_rewrites_then_relaxes_filters():
    deps = setup(EMPTY, EMPTY, GOOD, outcomes=[setup().search.outcomes[0]] * 3)
    ledger = Ledger()
    assert find(deps, ledger, date_from="2026-11-01", sender="김").evidence == (1,)
    assert ledger.research_used == 2
    assert [q for q, _ in deps.search.calls] == ["납품일?", "납품 일정", "납품 일정"]
    assert deps.search.calls[1][1]["mail_ids"] == {1}
    assert deps.search.calls[2][1]["date_from"] is None
    assert deps.search.calls[2][1]["mail_ids"] is None
    assert deps.search.calls[2][1]["in_attachments"] is True


def test_without_filters_rewrites_then_starts_direct_exploration():
    deps = setup(
        EMPTY, EMPTY, tool("report", quotes=[], note="없음"), outcomes=[SearchOutcome((), False)] * 2
    )
    ledger = Ledger()
    result = find(deps, ledger, in_attachments=True)
    assert result.evidence == () and ledger.research_used == 2
    assert [c[0] for c in deps.llm.calls] == ["qa_semantic_search", "qa_semantic_search", "qa_explore"]
    (message,) = deps.llm.calls[-1][1]
    assert "sh의 find나 grep으로 시작하세요" in message.text


@pytest.mark.parametrize("mode", ["grader", "direct"])
def test_research_not_limited_per_turn(mode):
    ledger = Ledger()
    hit = setup().search.outcomes[0]
    for _ in range(3):
        deps = setup({"quotes": []}, GOOD, outcomes=[SearchOutcome((), False), hit])
        result = find(deps, ledger, evidence_mode=mode, date_from="2026-11-01", history=True)
        assert result.evidence
        assert result.history[-1] == {"end": "found"}
        assert len(deps.search.calls) == 2
    assert ledger.research_used == 3


def test_keyword_only_flag_propagates():
    deps = setup(GOOD, outcomes=[SearchOutcome(setup().search.outcomes[0].candidates, True)])
    assert find(deps).notices == ("keyword_only",)


def test_images_of_relevant_mails_max_three():
    deps = setup(GOOD)
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=tuple(FileRef(str(n), None, None, "image", True, f"그림 {n}") for n in range(5)),
    )
    ledger = Ledger()
    result = find(deps, ledger)
    assert len(result.images) == 3
    assert [ledger.image(n).blob_hash for n in result.images] == ["0", "1", "2"]


@pytest.mark.parametrize(
    "response",
    [
        LlmResult('{"quotes":[{"source":1,"quote":"잘린', 1, "fake", "fake"),
        {"quotes": "잘못됨"},
        LlmResult("", 1, "fake", "fake", status="failed"),
    ],
)
def test_grader_invalid_reply_means_no_evidence_without_research(response):
    deps, ledger = setup(response), Ledger()
    assert find(deps, ledger).evidence == () and ledger.research_used == 0
    assert len(deps.search.calls) == 1


def test_llm_unavailable_propagates():
    with pytest.raises(LlmUnavailable):
        find(setup(LlmUnavailable("private")))


def test_cancel_between_steps():
    deps, ledger = setup(GOOD), Ledger()
    cancelled = False

    def check():
        if cancelled:
            raise InterruptedError

    def cancel():
        nonlocal cancelled
        cancelled = True

    deps.llm.after_call = cancel
    with pytest.raises(InterruptedError):
        semantic_search.semantic_search(BODY, deps=deps, ledger=ledger, budget=Budget(), check_cancel=check)
    assert ledger.numbers == frozenset()


def test_malformed_candidate_does_not_spend_research():
    deps = setup({"quotes": [{"source": True, "quote": "잘못된 원천 번호"}], "new_query": "다른 검색"})
    ledger = Ledger()
    assert find(deps, ledger).evidence == ()
    assert ledger.research_used == 0


def test_long_passages_fit_grader_context():
    original = setup().search.outcomes[0].candidates[0]
    outcome = SearchOutcome(tuple(replace(original, text=BODY * 1000) for _ in range(8)), False)
    deps = setup({"quotes": []}, outcomes=[outcome], input_chars=4000)
    ledger = Ledger()
    find(deps, ledger, explore_fallback=False, in_attachments=True)
    assert len(deps.llm.calls[0][1][0].text) < 4000


def test_multiline_input_fits_context_as_one_line_per_source():
    original = setup().search.outcomes[0].candidates[0]
    outcome = SearchOutcome(tuple(replace(original, text='"\\\n' * 10000) for _ in range(8)), False)
    deps = setup({"quotes": []}, outcomes=[outcome], input_chars=4000)
    ledger = Ledger()
    find(deps, ledger, explore_fallback=False, in_attachments=True)
    message = deps.llm.calls[0][1][0].text
    assert len(message) + 700 <= deps.llm.input_chars("qa_semantic_search", body_only=True)
    assert len(message.splitlines()) == 10


@pytest.mark.skipif(LOCAL_DISABLED, reason="로컬 LLM 옵트인")
def test_local_grader_marks_obvious_passage(tmp_path):
    deps, ledger = local_deps(tmp_path), Ledger()
    result = semantic_search.semantic_search(
        "납품은 언제로 확정되었나요?",
        deps=deps,
        ledger=ledger,
        budget=Budget(time_limit_s=180),
        check_cancel=lambda: None,
        explore_fallback=False,
    )
    assert result.evidence and "11월20일" in ledger.get(result.evidence[0]).text.replace(" ", "")


def test_direct_returns_all_eight_chunks_and_images_without_grading():
    original = setup().search.outcomes[0].candidates[0]
    candidates = tuple(replace(original, text=f"chunk {n}\n" + "x" * 2500) for n in range(9))
    deps = setup(outcomes=[SearchOutcome(candidates, False)])
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=tuple(FileRef(str(n), None, None, "image", True, f"image {n}") for n in range(5)),
    )
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None, evidence_mode="direct")
    result = executor.execute(tool("semantic_search", query="schedule"))
    for n, candidate in enumerate(candidates[:8], 1):
        entry = ledger.get(n)
        assert entry.kind == "chunk"
        assert entry.text == candidate.text[:2400]
        assert entry.part == "mail_body" and entry.owner_kind == "mail"
        assert f"[{n}] " in result and entry.text in result
    assert "chunk 8" not in result
    assert "image 2" in result and "image 3" not in result
    assert executor.steps[0]["mode"] == "direct"
    assert not deps.llm.calls
    assert len(deps.search.calls) == 1 and ledger.research_used == 0
    assert deps.search.calls[0][1]["evidence_chunks"] == 1


def test_direct_relaxes_filters_at_most_once():
    empty = SearchOutcome((), False)
    deps = setup(outcomes=[empty, empty])
    ledger = Ledger()
    assert find(deps, ledger, sender="Kim", evidence_mode="direct").evidence == ()
    assert [args["mail_ids"] for _, args in deps.search.calls] == [{1}, None]
    assert deps.llm.calls == [] and ledger.research_used == 1


def test_direct_without_filters_falls_back_to_okf_once():
    deps = setup(tool("report", quotes=[], note="missing"), outcomes=[SearchOutcome((), False)])
    ledger = Ledger()
    assert find(deps, ledger, evidence_mode="direct", in_attachments=True).evidence == ()
    assert len(deps.search.calls) == 1 and ledger.research_used == 1
    assert [call[0] for call in deps.llm.calls] == ["qa_explore"]


@pytest.mark.parametrize("mode", ["grader", "direct"])
def test_history_off_is_equivalent_to_legacy_evidence_and_side_effects(mode):
    plain_deps, traced_deps = setup(GOOD), setup(GOOD)
    plain_ledger, traced_ledger = Ledger(), Ledger()
    original = find(plain_deps, plain_ledger, evidence_mode=mode)
    traced = find(traced_deps, traced_ledger, evidence_mode=mode, history=True)
    assert original.history is None and traced.history
    assert replace(traced, history=None) == original
    assert traced_ledger.searched == plain_ledger.searched
    assert [traced_ledger.get(n) for n in traced.evidence] == [plain_ledger.get(n) for n in original.evidence]
    assert traced_ledger.research_used == plain_ledger.research_used

    def conditions(calls):
        return [(query, {k: v for k, v in args.items() if k != "check_cancel"}) for query, args in calls]

    assert conditions(traced_deps.search.calls) == conditions(plain_deps.search.calls)
    assert [(stage, [m.text for m in messages]) for stage, messages, *_ in traced_deps.llm.calls] == [
        (stage, [m.text for m in messages]) for stage, messages, *_ in plain_deps.llm.calls
    ]
    if mode == "direct":
        assert traced.history[0]["candidates"][0]["sent_chars"] == 0
        assert traced.history[1]["register"] == dict(
            n=1, mail_id=1, relevant=True, quote=None, registered=1, reason=None
        )


def test_semantic_search_history_records_candidate_trimming_quotes_and_search_strategies():
    from features.qa.fakes import row
    from mailmgr.features.qa.ports import Candidate

    first = Candidate(row(1), "attachment", "attachment_text", 2, "synthetic-hash", BODY * 200)
    rest = tuple(Candidate(row(n), "mail", "mail_body", None, None, BODY) for n in range(2, 10))
    bad_quote = "원문에 없는 합성 인용"
    grade = {"quotes": [{"source": 1, "quote": bad_quote}], "new_query": "납품 일정"}
    deps = setup(
        grade,
        {"quotes": []},
        EMPTY,
        GOOD,
        outcomes=[SearchOutcome((first, *rest), False)] * 3,
        input_chars=4700,
    )
    result = find(deps, date_to="2026-11-20", history=True)
    history = result.history
    assert [next(iter(event)) for event in history] == [
        "search",
        "grade",
        "register",
        "report_retry",
        "strategy",
        "search",
        "grade",
        "strategy",
        "search",
        "grade",
        "register",
        "end",
    ]
    first_round, second_round, third_round = [event for event in history if "search" in event]
    assert [r["search"] for r in (first_round, second_round, third_round)] == [1, 2, 3]
    assert [r["conditions"]["query"] for r in (first_round, second_round, third_round)] == [
        "납품일?",
        "납품 일정",
        "납품 일정",
    ]
    assert first_round["conditions"]["date_to"] == second_round["conditions"]["date_to"] == "2026-11-20"
    assert third_round["conditions"]["date_to"] is None
    assert [c["rank"] for c in first_round["candidates"]] == list(range(1, 9))
    (chunk,) = first_round["candidates"][0]["chunks"]
    model_input = deps.llm.calls[0][1][0].text
    prompt_source = model_input.splitlines()[2]
    assert prompt_source.endswith(chunk["text"])
    assert chunk["source"] == 1 and chunk["selected_by"] == "match"
    assert chunk["part"] == "attachment_text" and chunk["attachment_id"] == 2
    assert 0 < chunk["sent_chars"] < chunk["text_chars"] == len(first.text)
    assert history[1] == dict(
        grade=1,
        input=model_input,
        input_chars=len(model_input),
        status="done",
        output=json.dumps(grade, ensure_ascii=False),
        error=None,
        tokens=dict(input=0, cached_input=0, output=0),
        note="",
        new_query="납품 일정",
    )
    assert history[2]["register"] == dict(
        source=1,
        n=1,
        mail_id=1,
        quote=bad_quote,
        registered=None,
        reason="quote_mismatch",
    )
    assert [event for event in history if "strategy" in event] == [
        dict(strategy="rewrite", new_query="납품 일정"),
        dict(strategy="relax", new_query="납품 일정"),
    ]
    assert history[-2]["register"]["registered"] in result.evidence
    assert history[-1] == {"end": "found"}


def test_history_records_invalid_grader_output_and_cost():
    from mailmgr.features.qa.ports import TokenUsage

    deps = setup(LlmResult("합성 형식 오류", 1, "fake", "fake"), per_call=TokenUsage(8, 2, 3))
    result = find(deps, history=True)
    assert result.history[1]["output"] == "합성 형식 오류"
    assert result.history[1]["status"] == "failed"
    assert result.history[1]["error"] == "invalid_grade"
    assert result.history[1]["tokens"] == dict(input=8, cached_input=2, output=3)
    assert result.history[-1] == {"end": "invalid_grade"}


@pytest.mark.parametrize("mode", ["grader", "direct"])
@pytest.mark.parametrize("allow", [False, True])
def test_semantic_search_history_marks_or_runs_reader_fallback(mode, allow):
    replies = ([{"quotes": []}] if mode == "grader" else []) + [tool("report", quotes=[], note="")]
    deps = setup(*replies, outcomes=[SearchOutcome((), False)])
    result = find(deps, evidence_mode=mode, history=True, explore_fallback=allow, in_attachments=True)
    assert result.history[-3]["strategy"] == "explore"
    assert result.history[-1] == {"end": "explore" if allow else "would_explore"}
    if allow:
        assert result.history[-2]["explore"][-1] == {"end": "report"}
    else:
        assert result.history[-2] == {"would_explore": True}
    assert [call[0] for call in deps.llm.calls] == (
        (["qa_semantic_search"] if mode == "grader" else []) + (["qa_explore"] if allow else [])
    )


def test_history_records_attachment_versions_and_images_when_they_are_registered():
    from mailmgr.features.qa.ports import Candidate, FileVersion

    deps = setup(GOOD)
    candidate = Candidate(deps.read.mails[1].row, "attachment", "attachment_text", 9, "file-hash", BODY)
    deps.search.outcomes = [SearchOutcome((candidate,), keyword_only=True)]
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=(
            FileRef("file-hash", 9, "합성 첨부.docx", "document", False, None),
            FileRef("image-hash", 10, "합성 그림.png", "image", True, "합성 그림 설명"),
        ),
    )
    deps.read.versions["file-hash"] = (FileVersion("file-hash", "합성 첨부.docx", 2, 2, True, candidate.row),)
    result = find(deps, history=True)
    assert [next(iter(event)) for event in result.history] == [
        "search",
        "grade",
        "versions",
        "register",
        "images",
        "end",
    ]
    assert result.history[0]["keyword_only"] is True
    (version,) = result.history[2]["versions"]
    assert version["number"] == result.evidence[0]
    assert version["conditions"]["files"][0]["ordinal"] == 2
    (image,) = result.history[-2]["images"]
    assert image["number"] == result.images[0] and image["description"] == "합성 그림 설명"


def test_up_to_five_quotes_per_source_are_registered():
    quotes = [
        "납품은 11월 20일로",
        "11월 20일로 확정",
        "검수는 그 다음 주에",
        "그 다음 주에 진행합니다",
        "확정되었습니다. 검수는",
        "납품은 11월 20일로 확정되었습니다.",
    ]
    from mailmgr.features.qa.ports import Passage

    hit = setup().search.outcomes[0].candidates[0]
    other = Passage(hit.row, "mail", "quote", None, None, BODY)
    report = [{"source": source, "quote": quote} for source in (1, 2) for quote in quotes]
    deps = setup(
        {"quotes": report},
        {"quotes": [report[5]]},
        outcomes=[SearchOutcome((replace(hit, other_chunks=(other,)),), False)],
    )
    ledger = Ledger()
    result = find(deps, ledger, history=True)
    assert [ledger.get(n).text for n in result.evidence] == quotes[:5] * 2
    assert [ledger.get(n).part for n in result.evidence] == ["mail_body"] * 5 + ["quote"] * 5
    assert [
        r["source"] for e in result.history if (r := e.get("register")) and r["reason"] == "quote_limit"
    ] == [1, 2, 1]
    feedback = json.loads(deps.llm.calls[-1][1][-1].text)
    assert [item["index"] for item in feedback["rejected"]] == [6, 12]
    assert all("최대 5개" in item["reason"] for item in feedback["rejected"])


def test_grader_reports_numbered_sources_with_verbatim_table_and_source_rejections():
    from mailmgr.features.qa.ports import Passage

    hit = setup().search.outcomes[0].candidates[0]
    table = "| 항목 | 상태 |\n| --- | --- |\n| 납품일 | 확정 |"
    image_text = "그림에 명시된 승인 번호는 사십이입니다."
    hit = replace(
        hit,
        other_chunks=(
            Passage(hit.row, "attachment", "scan_text", 3, "pdf", table, file_name="표.pdf"),
            Passage(hit.row, "image", "image_text", 4, "image", image_text, file_name="결재.png"),
            Passage(hit.row, "mail", "quote", None, None, "한도를 넘은 조각입니다."),
        ),
    )
    deps = setup(
        {
            "quotes": [
                {"source": 1, "quote": image_text},
                {"source": 2, "quote": "| 납품일 | 확정 |"},
                {"source": 3, "quote": image_text},
                {"source": 4, "quote": "한도를 넘은 조각입니다."},
            ],
            "note": "채점 메모",
        },
        {"quotes": []},
        outcomes=[SearchOutcome((hit,), False)],
    )
    ledger = Ledger()
    result = find(deps, ledger, history=True)
    assert result.note == "채점 메모"
    assert [ledger.get(n).part for n in result.evidence] == ["scan_text", "image_text"]
    assert ledger.get(result.evidence[0]).table_header == "| 항목 | 상태 |"
    assert ledger.get(result.evidence[1]).header["file"] == "결재.png"
    message = deps.llm.calls[0][1][0].text
    banner, question, *sources = message.splitlines()
    assert banner == semantic_search.DATA_BANNER
    assert question == "질문: 납품일?"
    assert '"n"' not in message and '"candidates"' not in message
    heading = "mail:1·2026-11-01·담당자 <other@x>·납품 일정 1"
    assert sources == [
        f"[원천 1] (본문) {heading}·받는 사람: 나 <me@x>: {BODY}",
        f"[원천 2] (첨부 글) {heading}: {' '.join(table.splitlines())}",
        f"[원천 3] (이미지 글) {heading}: {image_text}",
    ]
    assert "header_source" not in result.history[0]["candidates"][0]
    assert [chunk["source"] for chunk in result.history[0]["candidates"][0]["chunks"]] == [1, 2, 3]
    assert result.history[1]["note"] == "채점 메모"
    assert [(r["source"], r["reason"]) for e in result.history if (r := e.get("register"))] == [
        (1, "quote_mismatch"),
        (2, None),
        (3, None),
        (4, "unknown_source"),
    ]


def test_semantic_search_uses_token_estimate_for_input_budget():
    original = setup().search.outcomes[0].candidates[0]
    content = "Z" * 8500
    hit = replace(original, text=content)
    deps = setup(
        {"quotes": [{"source": 1, "quote": "Z" * 20}]},
        outcomes=[SearchOutcome((hit,), False)],
        input_chars=6500,
    )
    observed = []

    def limit(stage, *, body_only=False, ratio=None):
        observed.append((stage, ratio))
        return 18000 if ratio == 0.5 else 6500

    deps.llm.input_chars = limit
    find(deps, explore_fallback=False)
    assert observed[0] == ("qa_semantic_search", 0.5)
    assert content in deps.llm.calls[0][1][0].text


def test_grader_splits_input_budget_per_chunk():
    from mailmgr.features.qa.ports import Passage

    original = setup().search.outcomes[0].candidates[0]
    text = '"\\\n' * 10000
    long_header = replace(original.row, subject="합성 제목 " * 100, sender_name="합성 발신자 " * 100)
    hit = replace(
        original,
        row=long_header,
        text=text,
        other_chunks=(Passage(long_header, "mail", "quote", None, None, text),) * 2,
    )
    deps = setup({"quotes": []}, outcomes=[SearchOutcome((hit,) * 8, False)], input_chars=5000)
    ledger = Ledger()
    result = find(deps, ledger, history=True, explore_fallback=False, in_attachments=True)
    sent = [s["sent_chars"] for c in result.history[0]["candidates"] for s in c["chunks"]]
    assert len(sent) == 24 and 0 < min(sent) == max(sent) < len(text)
    message = deps.llm.calls[0][1][0].text
    assert len(message) + 700 <= deps.llm.input_chars("qa_semantic_search", body_only=True)
    assert [line.split("]", 1)[0] for line in message.splitlines()[2:]] == [
        f"[원천 {number}" for number in range(1, 25)
    ]


@pytest.mark.parametrize(
    "reply",
    ({"quotes": []}, LlmResult('{"quotes":[{"source":1,"quote":"잘린', 1, "fake", "fake")),
)
def test_unquoted_attachment_adds_no_version_evidence(reply):
    from mailmgr.features.qa.ports import Candidate, FileVersion

    deps, ledger = setup(reply), Ledger()
    mail = deps.read.mails[1]
    candidate = Candidate(mail.row, "attachment", "attachment_text", 9, "file-hash", BODY)
    deps.search.outcomes = [SearchOutcome((candidate,), False)]
    deps.read.mails[1] = replace(mail, files=(FileRef("file-hash", 9, "합성.pdf", "document", True, None),))
    deps.read.versions["file-hash"] = (FileVersion("file-hash", "합성.pdf", 1, 1, True, mail.row),)

    assert find(deps, ledger, explore_fallback=False, in_attachments=True).evidence == ()
    assert ledger.numbers == frozenset()


def test_grader_registers_header_with_recipient_and_attachment_name():
    header = "받는 사람: 나 <me@x>"
    from features.qa.fakes import row
    from mailmgr.features.qa.ports import Candidate, Passage

    hit = setup().search.outcomes[0].candidates[0]
    other = Passage(hit.row, "mail", "quote", None, None, "추가 검수 안내입니다.")
    second = Candidate(row(2), "mail", "mail_body", None, None, "두 번째 합성 메일입니다.")
    subject = "납품 일정 1"
    sender = "담당자 <other@x>"
    attachment = "첨부: 합성 보고서.pdf"
    deps = setup(
        {
            "quotes": [
                {"source": 1, "quote": header},
                {"source": 1, "quote": attachment},
                {"source": 2, "quote": f"2026-11-01·{sender}·{subject}"},
            ]
        },
        outcomes=[SearchOutcome((replace(hit, other_chunks=(other,)), second), False)],
    )
    mail = deps.read.mails[1]
    deps.read.mails[1] = replace(
        mail, files=(FileRef("pdf", 7, "합성 보고서.pdf", "attachment", True, None),)
    )
    ledger = Ledger()

    result = find(deps, ledger, history=True, explore_fallback=False)

    assert [(ledger.get(n).part, ledger.get(n).text) for n in result.evidence] == [
        ("mail_body", header),
        ("mail_body", attachment),
        ("quote", f"2026-11-01·{sender}·{subject}"),
    ]
    assert len(deps.llm.calls) == 1
    first, second, third = deps.llm.calls[0][1][0].text.splitlines()[2:]
    heading = f"mail:1·2026-11-01·{sender}·{subject}"
    assert first == f"[원천 1] (본문) {heading}·{header}·{attachment}: {BODY}"
    assert second == f"[원천 2] (인용부) {heading}: {other.text}"
    assert third.startswith("[원천 3] (본문) mail:2·2026-11-02·")
    assert third.endswith("두 번째 합성 메일입니다.")


def test_grader_retries_report_with_same_mail_hint_and_keeps_first_evidence():
    header = "받는 사람: 나 <me@x>"
    hit = setup().search.outcomes[0].candidates[0]
    other = replace(hit, part="quote", text="검수는 확정 이후 시작합니다.")
    first = dict(quotes=[dict(source=1, quote=BODY), dict(source=2, quote=header)], note="첫 메모")
    retry = dict(
        quotes=[
            dict(source=1, quote=BODY.replace(" ", "")),
            dict(source=1, quote=header),
            dict(source=1, quote="없는 합성 문장입니다."),
        ],
        note="",
    )
    deps = setup(first, retry, outcomes=[SearchOutcome((replace(hit, other_chunks=(other,)),), False)])
    ledger = Ledger()

    result = find(deps, ledger, history=True)

    assert [ledger.get(n).text for n in result.evidence] == [BODY, header]
    assert ledger.numbers == {1, 2} and result.note == "첫 메모"
    assert [call[0] for call in deps.llm.calls] == ["qa_semantic_search", "qa_semantic_search"]
    first_messages, retry_messages = [call[1] for call in deps.llm.calls]
    assert retry_messages[0] == first_messages[0]
    assert retry_messages[1].type == "ai" and json.loads(retry_messages[1].text) == first
    feedback = json.loads(retry_messages[2].text)
    assert feedback["registered"] == [{"index": 1, "source": 1, "n": 1}]
    assert "본문은 원천 1" in feedback["rejected"][0]["reason"]
    (attempt,) = [event for event in result.history if event.get("report_retry")]
    assert attempt["feedback"] == feedback and attempt["status"] == "done"
    retry_items = [event["register"] for event in result.history if event.get("retry")]
    assert retry_items[0]["duplicate"] and retry_items[0]["registered"] == 1
    assert retry_items[1]["registered"] == 2 and retry_items[2]["reason"] == "quote_mismatch"


def test_grader_researches_after_retry_without_evidence():
    first = dict(quotes=[dict(source=1, quote="원문에 없는 문장입니다.")], new_query="기존 새 검색어")
    retry = dict(quotes=[dict(source=9, quote=BODY)], new_query="재보고 검색어")
    outcome = setup().search.outcomes[0]
    deps = setup(first, retry, dict(quotes=[dict(source=1, quote=BODY)]), outcomes=[outcome] * 2)
    ledger = Ledger()

    result = find(deps, ledger, history=True)

    assert [query for query, _ in deps.search.calls] == ["납품일?", "재보고 검색어"]
    assert result.evidence == (1,) and ledger.get(1).text == BODY
    assert len(deps.llm.calls) == 3
    assert [event["register"]["reason"] for event in result.history if "register" in event] == [
        "quote_mismatch",
        "unknown_source",
        None,
    ]


@pytest.mark.parametrize("with_quote", [True, False])
def test_semantic_search_delivers_grader_note(with_quote):
    quotes = [dict(source=1, quote=BODY)] if with_quote else []
    deps = setup(dict(quotes=quotes, note="합성   검색\n메모"), tool("report", quotes=[]))
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)

    text = executor.execute(tool("semantic_search", query="납품일", in_attachments=True))

    assert (BODY if with_quote else "근거 없음. 찾아본 조건:") in text
    assert "\n읽기·탐색 메모(근거 아님, 인용하지 않음): 합성 검색 메모\n" in text
    assert [call[0] for call in deps.llm.calls].count("qa_semantic_search") == 1


def test_grader_retry_fits_context_and_keeps_report_and_feedback():
    hit = setup().search.outcomes[0].candidates[0]
    hit = replace(hit, text=BODY * 100)
    first = dict(quotes=[dict(source=1, quote="없는 합성 문장입니다." * 175)])
    retry = dict(quotes=[dict(source=1, quote=BODY)])
    deps = setup(first, retry, input_chars=4000, outcomes=[SearchOutcome((hit,), False)])

    result = find(deps)

    assert result.evidence == (1,)
    retry_messages = deps.llm.calls[1][1]
    assert sum(len(m.text) for m in retry_messages) <= deps.llm.input_chars(
        "qa_semantic_search", body_only=True
    )
    assert json.loads(retry_messages[1].text) == first
    assert json.loads(retry_messages[-1].text)["rejected"]
    assert retry_messages[0].text.splitlines()[2].startswith("[원천 1] (본문)")
    assert len(retry_messages[0].text) < len(deps.llm.calls[0][1][0].text)


def test_quotes_beyond_forty_in_one_response_are_dropped_without_retry():
    from mailmgr.features.qa.ports import Candidate, Passage

    from .fakes import row

    parts = ["납품은 11월 20일로", "11월 20일로 확정", "검수는 그 다음 주에"]
    hits = [
        replace(
            Candidate(row(n), "mail", "mail_body", None, None, BODY),
            other_chunks=(Passage(row(n), "mail", "quote", None, None, BODY),),
        )
        for n in range(1, 9)
    ]
    # 원천 16개 × 3개 = 48개. 원천당 한도(5)에는 걸리지 않고 응답 전체 한도(40)에만 걸린다.
    report = [{"source": s, "quote": q} for s in range(1, 17) for q in parts]
    deps = setup({"quotes": report}, outcomes=[SearchOutcome(tuple(hits), False)])
    for n in range(2, 9):
        deps.read.mails[n] = replace(deps.read.mails[1], row=row(n))
    ledger = Ledger()
    result = find(deps, ledger, history=True)
    assert len(result.evidence) == semantic_search.MAX_RESPONSE_QUOTES == 40
    assert len([e for e in result.history if "register" in e]) == 40
    assert [e["quotes_over_limit"] for e in result.history if "quotes_over_limit" in e] == [8]
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_semantic_search"]


def test_grader_cut_at_output_limit_is_recorded_as_output_limit():
    deps = setup(LlmResult("", 1, "fake", "fake", status="failed", cut=True))
    result = find(deps, history=True)
    assert result.evidence == ()
    grade = next(e for e in result.history if "grade" in e)
    assert grade["error"] == "output_limit"
    assert result.history[-1] == {"end": "output_limit"}


FAILED_SEARCH = "근거 찾기에 실패했습니다(찾지 못한 것이 아님)"


@pytest.mark.parametrize(
    "response",
    [
        LlmResult('{"quotes":[{"source":1,"quote":"잘린', 1, "fake", "fake"),
        LlmResult("", 1, "fake", "fake", status="failed"),
    ],
)
def test_grader_failure_is_reported_as_failure_not_as_no_evidence(response):
    assert find(setup(response)).failed == "grade"
    text = Executor(setup(response), Ledger(), Budget(), lambda: None).execute(
        tool("semantic_search", query="납품")
    )
    assert FAILED_SEARCH in text and "근거 채점 모델의 응답을 받지 못했습니다" in text
    assert "근거 없음" not in text and "not_found라고 답하지 마세요" in text


def test_no_relevant_candidates_still_say_no_evidence():
    bad = {"quotes": [{"source": 1, "quote": "납품은 11월 21일로 확정되었습니다."}]}
    deps = setup(bad, {"quotes": []})
    result = find(deps, explore_fallback=False, in_attachments=True)
    assert result.failed == "" and result.evidence == ()
    executor = Executor(setup(bad, {"quotes": []}), Ledger(), Budget(), lambda: None)
    assert "근거 없음" in executor._evidence(result)
