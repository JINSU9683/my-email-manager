import json
from dataclasses import replace

import pytest

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import json_instruction, parse_cli_calls, parse_json_call
from mailmgr.features.qa import filter_tools, ports, tools
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.explore import NOTE_CHARS, row_header
from mailmgr.features.qa.ports import EvidenceResult, FileRef, MailDetails, MailGroup, MailText, RelatedThread
from mailmgr.features.qa.report import local_time, localize_dates, mail_line
from mailmgr.features.qa.tools import DATA_BANNER, MAIN_TOOLS, TOOL_RESULT_CHARS, Executor, validate_call

from .fakes import BODY, row, setup, tool


def test_tool_results_have_banner_and_cap():
    deps = setup()
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("list_mails"))
    assert text.startswith(DATA_BANNER + "\n")
    assert len(text) <= TOOL_RESULT_CHARS
    assert ledger.get(1).kind == "query"
    assert "summary" not in ledger.get(2).header


def test_list_mails_passes_new_conditions_and_shows_page_of_total():
    deps = setup()
    deps.read.mails = {
        i: MailText(replace(row(i), date=f"2026-11-{i:02d}T00:00:00Z"), (), "", ()) for i in range(1, 8)
    }
    ledger = Ledger()
    args = dict(recipient="me", domains=["hanbit-mt.example"], sender="!kim", to="!me", offset=3)
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", **args))
    query = deps.read.queries[-1]
    assert (query.sender, query.recipient, query.cc, query.to) == ("!kim", "me", None, "!me")
    assert query.domains == ("hanbit-mt.example",)
    assert "전체 7통 중 4~7번째" in text
    evidence = ledger.get(1)
    assert evidence.count == 7 and evidence.mail_ids == (4, 3, 2, 1)
    assert evidence.conditions["offset"] == 3 and evidence.conditions["domains"] == ["hanbit-mt.example"]


def test_list_mails_has_no_limit_and_shows_at_most_twenty_with_the_total(monkeypatch):
    deps = setup()
    deps.read.mails = {i: MailText(row(i), (), "", ()) for i in range(1, 26)}
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", sender="kim"))
    assert text.startswith(DATA_BANNER + "\n조회 조건 [1], 전체 25통 중 1~20번째")
    assert "외 5통 — 다음 쪽은 offset 20" in text
    evidence = ledger.get(1)
    assert (evidence.tool, evidence.label, evidence.count) == ("list_mails", "메일 목록", 25)
    assert len(evidence.mail_ids) == 20 and evidence.conditions["sender"] == "kim"
    for bad in (0, 20):
        with pytest.raises(ValueError):
            validate_call(tool("list_mails", limit=bad))


def test_main_tools_offer_list_mails_without_count_mails_folders_or_state():
    names = [t.name for t in MAIN_TOOLS]
    assert "count_mails" not in names and "sql_search" not in names
    list_mails = next(t for t in MAIN_TOOLS if t.name == "list_mails")
    assert {"folders", "state"}.isdisjoint(list_mails.parameters["properties"])


def test_list_mails_passes_subject_to_the_query():
    deps = setup()
    Executor(deps, Ledger(), Budget(), lambda: None).execute(
        tool("list_mails", subject=["FW", "반송"], recipient="kim@a.example")
    )
    query = deps.read.queries[-1]
    assert (query.subject, query.mail_ids, query.thread_ids) == (("FW", "반송"), (), ())
    assert query.recipient == "kim@a.example"


def test_list_mails_show_puts_recipients_and_attachments_in_each_mail_header():
    deps = setup()
    deps.read.mails = {1: MailText(row(1), (), "", ())}
    deps.read.details = {
        1: MailDetails(
            to=(("김철수", "kim@a.example"),), cc=((None, "lee@b.example"),), attachments=("일정.xlsx",)
        )
    }
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("list_mails", show=["recipients", "attachments"])
    )
    header = ledger.get(2).header
    assert header["to"] == ["김철수 <kim@a.example>"] and header["cc"] == ["lee@b.example"]
    assert header["attachments"] == ["일정.xlsx"]
    # 메일 줄은 그 메일이 든 스레드도 함께 보인다.
    assert "[2] mail:1 thread:1 2026-11-01Z 담당자 <other@x> | 납품 일정 1" in text
    assert "| 받는 사람: 김철수 <kim@a.example> | 참조: lee@b.example | 첨부: 일정.xlsx" in text
    assert '"mail_id"' not in text
    assert deps.read.detail_calls == [[1]]


def test_mail_line_is_one_short_text_line():
    header = {**row_header(row(3)), "to": ["가 <a@x>", "b@x"], "attachments": ["f.pdf"]}
    assert (
        mail_line(header)
        == "mail:3 2026-11-03Z 담당자 <other@x> | 납품 일정 3 | 받는 사람: 가 <a@x>, b@x | 첨부: f.pdf"
    )
    assert mail_line(header, thread_id=7).startswith("mail:3 thread:7 2026-11-03Z 담당자 <other@x> |")
    nameless = {**row_header(row(1)), "sender_name": "", "sender_address": ""}
    assert mail_line(nameless) == "mail:1 2026-11-01Z (보낸 사람 없음) | 납품 일정 1"
    assert mail_line({**row_header(row(1)), "sender_name": ""}).startswith("mail:1 2026-11-01Z other@x |")


@pytest.mark.parametrize("args", [{"sender": "!me"}, {"recipient": " !ME "}])
def test_negated_me_is_an_ordinary_exclusion(args):
    # !는 어느 값에나 "조건에 맞는 메일 중 그 사람을 뺀다"이다. !me도 따로 막지 않는다.
    deps = setup()
    Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", **args))
    query = deps.read.queries[-1]
    assert (query.sender, query.recipient) == (args.get("sender"), args.get("recipient"))


def _at_friday(deps):
    from datetime import datetime, timedelta, timezone

    return replace(deps, now=lambda: datetime(2026, 9, 4, 9, 0, tzinfo=timezone(timedelta(hours=9))))


def test_list_mails_period_is_resolved_with_the_reference_day_and_shown():
    deps = _at_friday(setup())
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("list_mails", period="last_week"))
    query = deps.read.queries[-1]
    assert (query.date_from, query.date_to) == ("2026-08-24", "2026-08-30")
    assert text.splitlines()[1].startswith("조회 조건 [1], 기간 2026-08-24~2026-08-30, 전체 ")
    conditions = executor.steps[-1]["conditions"]
    assert (conditions["period"], conditions["date_from"], conditions["date_to"]) == (
        "last_week",
        "2026-08-24",
        "2026-08-30",
    )
    assert ledger.get(1).conditions["date_from"] == "2026-08-24"
    # 같은 날짜 범위를 다른 표현으로 다시 부르면 같은 호출이다.
    again = executor.execute(tool("list_mails", period="2026-08-24~2026-08-30"))
    assert "이미 본 결과" in again


def test_open_ended_period_shows_only_the_given_side():
    deps = _at_friday(setup())
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", period="2026-09-01~"))
    assert (deps.read.queries[-1].date_from, deps.read.queries[-1].date_to) == ("2026-09-01", None)
    assert "기간 2026-09-01~," in text


def test_explore_spec_args():
    spec = next(t for t in MAIN_TOOLS if t.name == "explore")
    properties = spec.parameters["properties"]
    # 스레드 번호도 받으므로 mail_ids가 아니라 start_from이다(2026-11-29 사용자 결정).
    assert set(properties) == {"task", "start_from"}
    assert spec.parameters["required"] == ["task"]
    assert spec.description == "메일·스레드·첨부에서 근거를 직접 찾고 읽는다. 찾는 범위는 전체 자료다"
    assert properties["task"]["description"] == (
        "찾거나 확인할 내용. 찾는 값과 대상(차종·문서명·사람·기관)을 함께 적는다"
    )
    assert properties["start_from"]["maxItems"] == 5
    assert properties["start_from"]["description"] == (
        "출발점 메일 0~5개. mail:번호 또는 thread:번호(그 스레드의 마지막 메일). "
        "힌트일 뿐 이 메일 밖에서도 찾는다"
    )


def test_semantic_search_spec_args():
    spec = next(t for t in MAIN_TOOLS if t.name == "semantic_search")
    properties = spec.parameters["properties"]
    assert set(properties) == {"query", "period", "sender", "recipient", "to", "in_attachments"}
    assert spec.parameters["required"] == ["query"]
    assert properties["in_attachments"]["default"] is False
    assert spec.description == (
        "메일 본문(첨부는 in_attachments)을 하이브리드 검색해 실제 근거 문장을 찾는다. "
        "관련 후보가 없으면 코드가 검색어를 바꾸거나 조건을 풀어 다시 찾는다"
    )
    assert properties["query"]["description"] == (
        "찾을 내용. 질문의 대상(차종·문서명·사람·기관)과 찾는 값을 함께 넣는다. 짧은 낱말 하나만 넣지 않는다"
    )
    period = properties["period"]["description"]
    assert period.startswith(
        "메일을 보내거나 받은 시기를 질문이 정할 때만 넣는다(예: 이번 달 들어온 메일, 지난달 요청, "
        "작년 하반기 메일). 회의·마감·시험 날짜처럼 메일 내용 속 날짜는 넣지 않는다"
        "(그 메일은 보통 더 먼저 왔다). 질문에 시기가 없으면 넣지 않는다."
    )
    assert all(value in period for value in ("today", "this_week", "2026-09-03", "2026-09-01~2026-09-30"))
    assert "-7D" not in period and "-1M" not in period
    assert properties["in_attachments"]["description"] == (
        "true면 첨부 파일(문서·표·장표) 내용도 찾는다. 첨부 문서에 있을 내용이면 true"
    )
    list_properties = next(t for t in MAIN_TOOLS if t.name == "list_mails").parameters["properties"]
    for key in ("sender", "recipient", "to"):
        assert properties[key] is list_properties[key]


@pytest.mark.parametrize("evidence_mode", ("grader", "direct"))
@pytest.mark.parametrize("old_arg", ("variants", "people"))
def test_semantic_search_rejects_variants(evidence_mode, old_arg):
    deps = setup({"quotes": [{"source": 1, "quote": BODY}]})
    executor = Executor(deps, Ledger(), Budget(), lambda: None, evidence_mode=evidence_mode)
    text = executor.execute(tool("semantic_search", query="납품", **{old_arg: ["대체"]}))
    assert "도구 인자가 올바르지 않습니다" in text
    assert not deps.search.calls


def test_semantic_search_and_digest_period_take_period(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_search(**kwargs):
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(tools, "semantic_search", fake_search)
    with pytest.raises(Stop):
        Executor(_at_friday(setup()), Ledger(), Budget(), lambda: None).execute(
            tool("semantic_search", query="납품", period="-7D")
        )
    assert (seen["date_from"], seen["date_to"]) == ("2026-08-28", "2026-09-04") and "period" not in seen
    with pytest.raises(ValueError):
        validate_call(tool("digest_period"))
    # digest_period는 시작일이 있어야 하고, 열린 끝은 오늘까지로 본다.
    deps = _at_friday(setup())
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(
        tool("digest_period", period="~2026-08-31")
    )
    assert "시작일이 필요합니다" in text


@pytest.mark.parametrize(
    "name,args",
    [
        ("list_mails", {"period": "next_week"}),
        ("semantic_search", {"query": "x", "period": "-0D"}),
        ("digest_period", {"period": "9/1"}),
        ("list_mails", {"period": "2026-09-30~2026-09-01"}),
    ],
)
def test_invalid_period_lists_the_allowed_values_and_never_reaches_ports(name, args):
    deps = _at_friday(setup())
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool(name, **args))
    assert "period 값이 올바르지 않습니다" in text and "last_week" in text and "-7D" in text
    assert not ledger.numbers and not deps.search.calls and not getattr(deps.read, "queries", [])


def _local(value):
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")


def test_every_list_mails_argument_has_a_description():
    spec = next(t for t in MAIN_TOOLS if t.name == "list_mails")
    properties = spec.parameters["properties"]
    assert [name for name, prop in properties.items() if not prop.get("description")] == []
    assert "last_week" in properties["period"]["description"]
    assert "받은 메일 전부" in properties["recipient"]["description"]
    assert "To" in properties["to"]["description"] and "to_me" not in properties
    assert "오간 메일 전부" in properties["domains"]["description"]


def test_local_time_shows_pc_local_minutes_and_leaves_other_values():
    assert local_time("2026-09-02T23:50:32Z") == _local("2026-09-02T23:50:32Z")
    assert local_time("2026-09-02T23:50:32+00:00") == _local("2026-09-02T23:50:32Z")
    # 시간대가 없거나 읽지 못하는 값은 그대로 둔다.
    for value in ("2026-11-01", "2026-11-03Z", "", None, "어제"):
        assert local_time(value) == value


def test_localize_dates_changes_only_date_keys_in_nested_values():
    stamp = "2026-09-02T23:50:32Z"
    value = {"date": stamp, "rows": [{"date": stamp, "subject": stamp}], "header": {"date": None}}
    shown = localize_dates(value)
    assert shown == {
        "date": _local(stamp),
        "rows": [{"date": _local(stamp), "subject": stamp}],
        "header": {"date": None},
    }
    assert value["date"] == stamp


def test_mail_line_and_evidence_lines_show_local_time_but_ledger_keeps_utc():
    stamp = "2026-09-02T23:50:32Z"
    header = row_header(replace(row(1), date=stamp))
    assert mail_line(header).startswith(f"mail:1 {_local(stamp)} 담당자 <other@x> |")
    ledger = Ledger()
    n = ledger.add_passage(1, BODY, "납품은 11월 20일로 확정되었습니다.", header=header)
    text = "\n".join(tools.evidence_lines(ledger, (n,)))
    assert _local(stamp) in text and stamp not in text
    assert ledger.get(n).header["date"] == stamp


def test_list_mails_cut_list_says_the_next_offset_and_shown_range(monkeypatch):
    deps = setup()
    deps.read.mails = {i: MailText(replace(row(i), summary="요약 " * 100), (), "", ()) for i in range(1, 21)}
    full = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", offset=0))
    assert "전체 20통 중 1~20번째" in full and "다음 쪽" not in full
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", 900)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", offset=0))
    shown = text.count(" | 납품 일정 ")
    assert 0 < shown < 20 and len(text) <= 900
    assert f"전체 20통 중 1~{shown}번째" in text
    assert f"외 {20 - shown}통 — 다음 쪽은 offset {shown}" in text


def test_list_mails_shortens_summaries_before_dropping_them(monkeypatch):
    deps = setup()
    deps.read.mails = {i: MailText(replace(row(i), summary="가" * 300), (), "", ()) for i in range(1, 4)}
    full = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails"))
    assert "가" * 300 in full
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", len(full) - 10)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails"))
    assert text.count("요약(안내용): " + "가" * 100 + "\n") + text.endswith("가" * 100) == 3
    assert "가" * 101 not in text


def test_list_mails_show_caps_people_and_files_per_mail():
    deps = setup()
    deps.read.mails = {1: MailText(row(1), (), "", ())}
    people = tuple((f"사람{i}", f"p{i}@x") for i in range(13))
    files = tuple(f"f{i}.pdf" for i in range(12))
    deps.read.details = {1: MailDetails(to=people, cc=(), attachments=files)}
    ledger = Ledger()
    Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("list_mails", show=["recipients", "attachments"])
    )
    header = ledger.get(2).header
    assert len(header["to"]) == 11 and header["to"][-1] == "외 3명"
    assert len(header["attachments"]) == 11 and header["attachments"][-1] == "외 2개"
    assert "cc" not in header


def test_list_mails_group_by_shows_counts_as_one_query_evidence():
    deps = setup()
    deps.read.mails = {i: MailText(row(i), (), "", ()) for i in range(1, 6)}
    deps.read.groups = [MailGroup("kim@a.example", 3, "김철수"), MailGroup("lee@b.example", 2, None)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", group_by="sender"))
    assert text == DATA_BANNER + (
        "\n조회 조건 [1]: 전체 5통 · 보낸 사람별 2묶음\n김철수 <kim@a.example>: 3통\nlee@b.example: 2통"
    )
    evidence = ledger.get(1)
    assert (evidence.label, evidence.count, evidence.mail_ids) == ("묶어 세기", 5, ())
    assert evidence.conditions["group_by"] == "sender"
    assert evidence.conditions["groups"] == [["김철수 <kim@a.example>", 3], ["lee@b.example", 2]]
    assert ledger.numbers == {1} and deps.read.group_calls == ["sender"]


def test_list_mails_group_by_sender_without_address_shows_the_name_only():
    deps = setup()
    deps.read.groups = [MailGroup("", 2, "길상훈"), MailGroup("", 1, None)]
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", group_by="sender"))
    assert text.endswith("\n길상훈: 2통\n(주소 없음): 1통")


def test_list_mails_group_by_shows_thirty_groups_and_the_rest_as_a_count():
    deps = setup()
    deps.read.groups = [MailGroup(f"2026-11-{i:02d}", 1) for i in range(1, 36)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", group_by="date"))
    assert text.count("통\n") == 30 and text.endswith("외 5묶음")
    assert len(ledger.get(1).conditions["groups"]) == 30


def test_list_mails_me_condition_keeps_my_addresses_for_verification():
    deps = setup()
    ledger = Ledger()
    Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", sender="me"))
    conditions = ledger.get(1).conditions
    assert conditions["sender"] == "me" and conditions["me"] == list(deps.read.identity().addresses)
    ledger = Ledger()
    Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", sender="kim"))
    assert "me" not in ledger.get(1).conditions


def test_list_mails_page_past_the_end_says_so():
    deps = setup()
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_mails", offset=5))
    assert "전체 1통 중 보일 메일 없음" in text


@pytest.mark.parametrize(
    "args",
    [{"recipient": "!kim"}, {"to": "!me"}, {"to": "kim"}, {"sender": "me"}, {"domains": ["a.example"] * 5}],
)
def test_new_list_conditions_validate(args):
    validate_call(tool("list_mails", **args))


@pytest.mark.parametrize(
    "args",
    [
        {"direction": "sent"},
        {"domains": ["a"] * 6},
        {"domains": []},
        {"to_me": True},
        {"to": True},
        {"cc": "me"},
        {"offset": -1},
        {"limit": 0},
        {"folders": ["1"]},
        {"state": "indexed"},
        {"participant": "kim"},
        {"subject": []},
        {"subject": ["a"] * 6},
        {"subject": [""]},
        {"mail_ids": [0]},
        {"mail_ids": list(range(1, 52))},
        {"show": ["body"]},
        {"group_by": "recipient"},
    ],
)
def test_bad_list_conditions_are_rejected(args):
    with pytest.raises(ValueError):
        validate_call(tool("list_mails", **args))


def _contacts():
    return [
        ports.ContactRecord("me@x", "나", "볼트", "PE팀", "책임연구원", {"title": 5}),
        ports.ContactRecord(
            "lee@v.example",
            "이수연",
            "볼트모빌리티㈜",
            "파워트레인개발실 PE팀",
            "팀장",
            {"org": 9, "dept": 9, "title": 3},
            (475, "[주간] PE팀 주간 회의 결과"),
            (240, "게이트 드라이버 공용 검토 회의"),
            {"dept": "차량개발PM팀", "title": "책임"},
        ),
        ports.ContactRecord("ptd-all@v.example", "파워트레인개발실 전체"),
    ]


def test_find_people_shows_fields_and_threads_not_signatures():
    deps = setup()
    deps.read.contact_records = _contacts()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_people", query="PE팀 팀장"))
    lines = text.splitlines()
    assert lines[1] == '조회 조건 [1]: 사람 찾기 "PE팀 팀장" · 가까운 순 2명'
    # 2026-11-29 사용자 결정: 나는 목록에서 빼고 "나:" 줄도 보이지 않는다(내 소속은 메인 첫 메시지).
    assert not any(line.startswith("나:") for line in lines) and "me@x" not in text
    # 바뀐 칸은 지금 값 뒤에 바로 앞 값을 짧게 붙인다(날짜 없음).
    assert (
        lines[2] == "1. 이수연 <lee@v.example> · 볼트모빌리티㈜ · "
        "파워트레인개발실 PE팀(이전 차량개발PM팀) · 팀장(이전 책임)"
    )
    assert lines[3] == "   최근 보낸 스레드: thread:475 [주간] PE팀 주간 회의 결과"
    assert lines[4] == "   가장 많이 보낸 스레드: thread:240 게이트 드라이버 공용 검토 회의"
    assert lines[5] == "2. 파워트레인개발실 전체 <ptd-all@v.example>"
    assert lines[-1] == "도메인: v.example 2명"
    for word in ("서명", "보낸 메일", "통(", "받는 사람·참조"):
        assert word not in text
    assert deps.read.contact_calls == [("PE팀 팀장", 10)]  # 늘 10명
    evidence = ledger.get(1)
    assert evidence.kind == "query" and evidence.tool == "find_people"
    assert evidence.mail_ids == (9, 3)
    assert evidence.conditions["columns"] == [
        "name",
        "address",
        "org",
        "dept",
        "title",
        "evidence_mail_id",
        "recent_thread",
        "busiest_thread",
        "previous",
    ]
    assert evidence.conditions["rows"][0] == [
        "이수연",
        "lee@v.example",
        "볼트모빌리티㈜",
        "파워트레인개발실 PE팀",
        "팀장",
        9,
        475,
        240,
        {"dept": "차량개발PM팀", "title": "책임"},
    ]


def test_find_people_shows_up_to_ten_without_total():
    # 2026-11-29 사용자 결정: limit 인자 없이 늘 최대 10명을 보인다.
    deps = setup()
    deps.read.contact_records = [ports.ContactRecord(f"p{i}@v.example", f"사람{i}") for i in range(1, 13)]
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("find_people", query="v"))
    lines = text.splitlines()
    assert deps.read.contact_calls == [("v", 10)]
    # 2026-11-29 사용자 결정: 후보 순위 목록이라 전체 인원("12명 중", "외 2명")은 보이지 않는다.
    assert lines[1] == '조회 조건 [1]: 사람 찾기 "v" · 가까운 순 10명'
    assert "10. 사람10 <p10@v.example>" in lines and "사람11" not in text
    assert "12명" not in text and not any(line.startswith("외 ") for line in lines)


def test_find_people_no_longer_takes_limit():
    spec = next(t for t in tools.MAIN_TOOLS if t.name == "find_people").native()["function"]
    assert list(spec["parameters"]["properties"]) == ["query"]
    deps = setup()
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("find_people", query="v", limit=3))
    assert "올바르지" in text and not getattr(deps.read, "contact_calls", [])


def test_find_people_length_cut_matches_head_and_ledger():
    # 글 길이로 사람을 뺐으면 머리 줄의 수와 장부(행·메일)도 보인 사람만 센다.
    deps = setup()
    deps.read.contact_records = [
        *_contacts()[:2],
        ports.ContactRecord("park@v.example", "박서준", "볼트모빌리티㈜", evidence={"org": 7}),
    ]
    ledger = Ledger()
    text, conditions = filter_tools.find_people(deps, ledger, "v", lambda t: "2. " not in t)
    lines = text.splitlines()
    assert lines[0] == '조회 조건 [1]: 사람 찾기 "v" · 가까운 순 1명'
    assert "박서준" not in text and not any(line.startswith("외 ") for line in lines)
    evidence = ledger.get(1)
    assert evidence.count == 1 and evidence.mail_ids == (9, 3)
    assert [row[0] for row in conditions["rows"]] == ["이수연"]
    assert lines[-1] == "도메인: v.example 1명"


def _long_people(count, *, dept_pad=60, title_pad=80):
    return [
        ports.ContactRecord(
            f"person{i}@v.example",
            f"사람{i}",
            "볼트모빌리티㈜",
            "파워트레인개발실 " + "가" * dept_pad,
            "책임연구원",
            {"org": i},
            (100 + i, "제목 " + "나" * title_pad),
            (200 + i, "제목 " + "다" * title_pad),
        )
        for i in range(1, count + 1)
    ]


def test_find_people_drops_threads_from_the_back_before_people():
    # 2026-11-29 사용자 결정: 1,500자에 10명이 다 들지 않으면 뒷사람부터 스레드 줄을 빼고,
    # 그래도 넘칠 때만 사람을 뺀다.
    deps = setup()
    deps.read.contact_records = _long_people(10, dept_pad=10, title_pad=30)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_people", query="v"))
    body = text.split("\n", 1)[1]
    lines = body.splitlines()
    assert len(body) <= 1500
    assert lines[0] == '조회 조건 [1]: 사람 찾기 "v" · 가까운 순 10명'
    with_threads = [i for i in range(1, 11) if f"thread:{100 + i} " in body]
    # 앞사람은 스레드 줄을 지키고, 뺀 사람은 맨 뒤부터 이어진다.
    assert with_threads and with_threads == list(range(1, len(with_threads) + 1)) and len(with_threads) < 10
    assert any(line.startswith("10. 사람10 <person10@v.example>") for line in lines)
    # 장부 행도 보인 것과 같다: 스레드 줄을 뺀 사람은 스레드 칸이 비어 있다.
    rows = ledger.get(1).conditions["rows"]
    assert [r[6] is not None for r in rows] == [i in with_threads for i in range(1, 11)]


def test_find_people_result_stays_within_1500_chars():
    # 스레드 줄을 모두 빼도 넘치면 그때 뒤 사람부터 뺀다.
    deps = setup()
    deps.read.contact_records = _long_people(10, dept_pad=150)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("find_people", query="v"))
    body = text.split("\n", 1)[1]
    assert len(body) <= 1500
    head = body.splitlines()[0]
    assert head.startswith('조회 조건 [1]: 사람 찾기 "v" · 가까운 순 ')
    assert head != '조회 조건 [1]: 사람 찾기 "v" · 가까운 순 10명'
    assert "thread:" not in body


def test_find_people_description_mentions_threads_and_address_use():
    spec = next(t for t in tools.MAIN_TOOLS if t.name == "find_people").native()["function"]
    # 2026-11-29 사용자 결정: 주소는 list_mails만이 아니라 다른 도구의 사람 조건에도 쓴다.
    assert "스레드" in spec["description"] and "list_mails" not in spec["description"]
    assert "다른 도구의 사람 조건(sender·recipient·to)" in spec["description"]
    assert "나는 따로" not in spec["description"]
    properties = spec["parameters"]["properties"]
    assert [name for name, prop in properties.items() if not prop.get("description")] == []


def _digest_deps(*responses, threads=None):
    deps = setup(*responses)
    bodies = {
        1: "박지훈 책임님,\n\n안녕하세요.\n납품은 11월 20일로 확정되었습니다. 검수는 다음 주에 진행합니다.",
        2: "검수는 그 다음 주에 진행합니다.",
        3: "그린로드 충전 중단이 재발했습니다. 회신 부탁드립니다.",
        4: "TMS 업로드 실패 알림입니다.",
    }
    tids = {1: 1, 2: 1, 3: 2, 4: 3}
    deps.read.mails = {
        i: MailText(replace(row(i), thread_id=tids[i], sender_name=f"보낸이{i}"), (), body, ())
        for i, body in bodies.items()
    }
    deps.read.cards = {
        1: ports.ThreadCard("카드 요약은 보이지 않아야 함", (), (_card_item(1),), 0),
    }
    deps.read.period = ports.PeriodThreads(
        threads
        or (
            ports.PeriodThread(1, (1, 2), 2, 0, "2026-11-02Z"),
            ports.PeriodThread(2, (3,), 1, 1, "2026-11-03Z"),
            ports.PeriodThread(3, (4,), 1, 0, "2026-11-04Z"),
        ),
        total=len(threads) if threads else 3,
        record_only=1,
    )
    return deps


def _digest(deps, ledger=None, **args):
    args = {"period": "2026-11-01~2026-11-30", **args}
    return Executor(deps, ledger or Ledger(), Budget(), lambda: None).execute(tool("digest_period", **args))


def test_digest_period_picks_threads_with_llm_and_shows_original_sentences():
    deps = _digest_deps({"threads": [2, 1]})
    ledger = Ledger()
    text = _digest(deps, ledger, question="급한 이슈", limit=2)
    lines = text.splitlines()[1:]
    assert lines[0] == (
        "기간 정리 [1]: 2026-11-01~2026-11-30 · 스레드 3개(기록 전용만 있는 스레드 1개 뺌) · "
        "후보 3개 중 2개를 질문 기준으로 고름"
    )
    assert lines[1].startswith("thread:2 납품 일정 3 | 이 기간 1통(나에게 직접 1) | ")
    assert lines[2] == "  [2] 2026-11-03 보낸이3: 그린로드 충전 중단이 재발했습니다."
    assert lines[3].startswith("thread:1 납품 일정 2 | 이 기간 2통 | ")
    # 최근 메일 먼저, 인사·호칭 줄은 건너뛴 첫 문장 원문
    assert lines[4] == "  [3] 2026-11-02 보낸이2: 검수는 그 다음 주에 진행합니다."
    assert lines[5] == "  [4] 2026-11-01 보낸이1: 납품은 11월 20일로 확정되었습니다."
    assert lines[6].startswith("  [5] 요청(안내용): 납품 안내문 준비")
    assert "카드 요약" not in text and "TMS" not in text
    stage, messages, _, _ = deps.llm.calls[0]
    assert stage == "qa_digest_rank" and "급한 이슈" in messages[0].content
    assert "카드 요약은 보이지 않아야 함" in messages[0].content  # 고르기 입력에는 쓴다
    query = ledger.get(1)
    assert (query.tool, query.count, query.mail_ids) == ("digest_period", 3, (1, 2, 3))
    assert query.conditions["method"] == "llm" and query.conditions["question"] == "급한 이슈"
    assert [ledger.get(n).kind for n in (2, 3, 4, 5)] == ["passage"] * 4
    assert ledger.get(2).text == "그린로드 충전 중단이 재발했습니다."


@pytest.mark.parametrize("response", [RuntimeError("down"), {"threads": "x"}])
def test_digest_period_falls_back_to_score_order_when_ranking_fails(response):
    deps = _digest_deps(response)
    text = _digest(deps, question="주요 이슈", limit=2)
    assert "후보 3개 중 2개를 점수 순으로 보임(고르기 실패)" in text
    assert text.index("납품 일정 2") < text.index("납품 일정 3")


def test_digest_period_without_question_or_few_candidates_skips_the_model():
    deps = _digest_deps()
    assert "점수 순으로 보임" in _digest(deps, limit=2)
    assert "후보 3개 중 3개" in _digest(deps, question="주요 이슈", limit=5)
    assert deps.llm.calls == []


def test_digest_period_passes_topic_and_to_me_and_reports_fallbacks():
    deps = _digest_deps()
    deps.read.period = replace(deps.read.period, keyword_hits=0)
    text = _digest(deps, topic="EG250 인버터", to_me=True)
    assert deps.read.period_calls[-1][3] == ("eg250", "인버터")
    assert "주제 낱말에 맞는 메일이 없어 기간 전체에서 고름" in text
    # to_me: 나에게 직접 온 메일이 있는 스레드만
    assert "납품 일정 3" in text and "납품 일정 2 |" not in text


def test_digest_period_caps_candidates_at_60_and_says_so():
    threads = tuple(ports.PeriodThread(1, (1,), 1, 0, "2026-11-01Z") for _ in range(60))
    deps = _digest_deps({"threads": [1]}, threads=threads)
    deps.read.period = replace(deps.read.period, total=75)
    text = _digest(deps, question="주요 이슈", limit=1)
    assert "후보 75개 중 60개만 검토(기간·주제를 좁히면 더 정확)" in text
    assert deps.read.period_calls[-1][2] is False
    assert deps.llm.calls[0][1][0].content.count('"n":') == 60


def test_digest_period_drops_items_then_extra_mail_lines_then_threads(monkeypatch):
    deps = _digest_deps()
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", 330)
    ledger = Ledger()
    text = _digest(deps, ledger)
    assert len(text) <= 330
    assert "납품 안내문 준비" not in text and "검수는 그 다음 주에" in text
    assert "납품은 11월 20일로" not in text  # 둘째 메일 줄은 항목 다음에 뺀다
    shown = {ledger.get(n).text for n in ledger.numbers if ledger.get(n).kind == "passage"}
    assert "납품은 11월 20일로 확정되었습니다." not in shown


def test_find_people_without_match_says_so():
    deps = setup()
    deps.read.contact_records = []
    deps.read.mention = [("hanbit.example", 4), ("z.example", 1)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_people", query="한빛모터텍"))
    assert "맞는 사람 없음" in text
    # 이름·서명에 없는 기관 이름은 그 이름이 나온 메일의 바깥 도메인으로 알린다.
    expected = "제목·본문에 이 말이 나온 메일의 바깥 도메인: hanbit.example 4통, z.example 1통"
    assert text.splitlines()[-1] == expected
    assert deps.read.mention_calls == [(["한빛모터텍"], ("x",))]
    assert ledger.get(1).conditions["mention_domains"] == [["hanbit.example", 4], ["z.example", 1]]


def test_find_people_with_match_still_shows_mention_domains():
    # 옛 도메인 사람만 맞아도 본문에 나온 새 도메인을 알린다(1차 측정 L-09 "제이원기어").
    deps = setup()
    deps.read.contact_records = [ports.ContactRecord("a@jwgear.example", "제이원 담당")]
    deps.read.mention = [("jw-drive.example", 6), ("jwgear.example", 2)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_people", query="제이원"))
    lines = text.splitlines()
    assert lines[-2] == "도메인: jwgear.example 1명"
    assert (
        lines[-1] == "제목·본문에 이 말이 나온 메일의 바깥 도메인: jw-drive.example 6통, jwgear.example 2통"
    )
    assert ledger.get(1).conditions["mention_domains"][0] == ["jw-drive.example", 6]


def test_hundred_mail_thread_result_is_capped_with_remainder_count():
    deps = setup()
    deps.read.mails = {i: MailText(replace(row(i), subject="제목" * 200), (), "", ()) for i in range(1, 101)}
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("thread_status", id="mail:1", view="mails")
    )
    assert len(text) <= TOOL_RESULT_CHARS
    assert "외 " in text and "통" in text
    assert ledger.get(1).count == 100
    assert len(ledger.get(1).mail_ids) == 100


def _thread_result(deps, **args):
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("thread_status", id="mail:1", **args))
    return text, ledger


def _card_item(mail_id=1, **changes):
    return replace(
        ports.CardItem(
            "action", "납품 안내문 준비", mail_id, "납품은 11월 20일로 확정되었습니다.", "민수", "금요일"
        ),
        **changes,
    )


def test_thread_status_shows_card_lines_with_roles_and_falls_back_to_mail_summary():
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    deps.read.cards = {1: ports.ThreadCard("납품 협의", ((1, "검수 일정 요청", "request"),), (), 0)}
    text, ledger = _thread_result(deps, view="mails")

    assert "카드 요약(안내용)" not in text
    assert " · 요청 · 한 줄(안내용): 검수 일정 요청" in text
    assert "요약(안내용): 안내용 요약" in text.split("마지막 [3]", 1)[1]
    assert all(ledger.get(n).kind != "passage" for n in ledger.numbers)


def test_card_items_are_registered_as_passages_after_reverification():
    deps = setup()
    deps.read.mails[1] = replace(deps.read.mails[1], body="| 납품 확정 | 11월 20일 |")
    good = _card_item(quote="납품 확정 11월 20일")
    bad = _card_item(text="틀린 날짜 안내", quote="납품은 11월 21일로 확정되었습니다.")
    deps.read.cards = {1: ports.ThreadCard("일정 확인", (), (good, bad), 0)}
    text, ledger = _thread_result(deps, view="items")

    assert '항목:\n[2] 요청(안내용): 납품 안내문 준비 — 원문: "| 납품 확정 | 11월 20일 |"' in text
    assert "틀린 날짜 안내" not in text and "11월 21일" not in text
    assert ledger.numbers == {1, 2}
    assert ledger.get(1).conditions == {"mail_id": 1, "view": "items"}
    assert (ledger.get(2).kind, ledger.get(2).text) == ("passage", "| 납품 확정 | 11월 20일 |")


def test_summary_lines_and_item_text_cannot_be_cited():
    deps = setup()
    deps.read.cards = {
        1: ports.ThreadCard("스레드 요약 문구", ((1, "메일 한 줄 문구", "report"),), (_card_item(),), 0)
    }
    overview, overview_ledger = _thread_result(deps)
    items, items_ledger = _thread_result(deps, view="items")
    assert "보고 · 한 줄(안내용): 메일 한 줄 문구" in overview
    assert "항목: 결정 0 · 변경 0 · 결과 0 · 요청 1 — 근거 문장은 view=items" in overview
    assert "납품 안내문 준비" not in overview and _card_item().quote not in overview
    assert "스레드 요약 문구" in overview and "스레드 요약 문구" not in items
    assert "담당 민수, 기한 금요일, 안내용" in items and "마지막" not in items
    assert overview_ledger.get(2).kind == "meta"
    assert items_ledger.get(2).text == _card_item().quote
    assert "납품 안내문 준비" not in repr(items_ledger.get(2))


def test_stale_card_shows_new_mail_count():
    deps = setup()
    deps.read.cards = {1: ports.ThreadCard("납품 협의", (), (), 2)}
    text, _ = _thread_result(deps)
    assert "카드 요약(안내용): 납품 협의 · 카드 이후 새 메일 2통 — 원문으로 확인" in text
    items, ledger = _thread_result(deps, view="items")
    assert items.splitlines()[-1] == "항목 없음"
    assert ledger.numbers == {1}


@pytest.mark.parametrize("related_count", [1, 5])
def test_similar_threads_are_labelled_and_never_duplicate_related_threads(related_count):
    deps = setup()
    deps.read.cards = {1: ports.ThreadCard("납품 협의", (), (), 0)}
    related_ids = tuple(range(2, 2 + related_count))
    excluded, first, second, extra = range(2 + related_count, 6 + related_count)
    related = tuple(
        RelatedThread(mid, f"기존 관련 스레드 {mid}", None, 1, row(mid), "subject") for mid in related_ids
    )
    neighbors = tuple(
        replace(
            related[0],
            thread_id=mid,
            subject=f"비슷한 후보 {mid}",
            last=row(mid),
            card_summary=f"카드 안내 {mid}",
        )
        for mid in (*related_ids, excluded, first, second, extra)
    )
    deps.read.related = related
    deps.read.mails.update(
        {
            mid: MailText(replace(row(mid), thread_id=mid), (), BODY, ())
            for mid in (*related_ids, first, second, extra)
        }
    )
    deps.search.neighbors = neighbors
    text, ledger = _thread_result(deps)

    lines = text.split("관련 스레드:\n", 1)[1].splitlines()
    assert len(lines) == related_count + 2
    assert all(
        f"기존 관련 스레드 {mid}" in line
        for mid, line in zip(related_ids, lines[:related_count], strict=True)
    )
    assert f"비슷한 후보 {first}" in lines[-2]
    assert f"비슷한 후보 {second}" in lines[-1]
    assert text.count("내용이 비슷함(다른 건일 수 있음)") == 2
    assert f"마지막 [{related_count + 3}] · 내용이 비슷함" in lines[-2]
    assert "안내용 요약" not in "\n".join(lines) and "카드 안내" not in text
    assert "(메일 번호" not in text
    assert all(f"비슷한 후보 {mid} |" not in text for mid in (*related_ids, excluded, extra))
    assert {ledger.get(n).mail_id for n in ledger.numbers if ledger.get(n).kind == "meta"} == {
        1,
        *related_ids,
        first,
        second,
    }


def test_thread_mails_drops_all_summaries_before_dropping_middle_mails(monkeypatch):
    deps = setup()
    deps.read.mails = {
        mid: MailText(replace(row(mid), summary="메일 안내 " * 20), (), BODY, ()) for mid in range(1, 10)
    }
    deps.read.parents = {9: 5}
    deps.read.cards = {
        1: ports.ThreadCard(
            "카드 요약 유지",
            ((1, "카드의 메일별 안내 " * 10, "answer"),),
            (),
            0,
        )
    }
    full, _ = _thread_result(deps, view="mails")
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", len(full) - 1)
    no_summaries, ledger = _thread_result(deps, view="mails")
    assert "한 줄(안내용)" not in no_summaries and "메일 안내" not in no_summaries
    assert "mail:5 " in no_summaries and "회신 대상 [6]" in no_summaries
    assert ledger.numbers == set(range(1, 11))

    limit = len(no_summaries) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps, view="mails")
    assert len(text) <= limit and "외 4통" in text
    assert "mail:5 " not in text and "회신 대상" not in text and "메일 안내" not in text
    assert ledger.get(1).mail_ids == tuple(range(1, 10))
    assert [ledger.get(n).mail_id for n in sorted(ledger.numbers - {1})] == [1, 2, 7, 8, 9]
    assert all(f"[{n}]" in text for n in ledger.numbers)


def test_thread_items_drops_oldest_items_before_registering_passages(monkeypatch):
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    deps.read.cards = {
        1: ports.ThreadCard("", (), (_card_item(2, text="최근 항목"), _card_item(1, text="오래된 항목")), 0)
    }
    full, _ = _thread_result(deps, view="items")
    assert full.index("오래된 항목") < full.index("최근 항목")
    limit = len(full) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps, view="items")

    assert len(text) <= limit
    assert "항목 외 1개" in text and "[2] 요청(안내용): 최근 항목" in text and "오래된 항목" not in text
    assert ledger.get(1).mail_ids == (1, 2)
    assert ledger.numbers == {1, 2}
    assert (ledger.get(2).kind, ledger.get(2).mail_id) == ("passage", 2)


def test_thread_overview_drops_related_from_the_end_before_registering(monkeypatch):
    deps = setup()
    deps.read.related = (
        RelatedThread(10, "가까운 스레드", None, 1, row(10), "conversation"),
        RelatedThread(11, "뒤쪽 스레드", None, 1, row(11), "subject"),
    )
    full, _ = _thread_result(deps)
    limit = len(full) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps)

    assert len(text) <= limit
    assert "가까운 스레드" in text and "뒤쪽 스레드" not in text and "요약(안내용)" in text
    assert ledger.numbers == {1, 2, 3}
    assert [ledger.get(n).mail_id for n in (2, 3)] == [1, 10]


@pytest.mark.parametrize("view", ["overview", "mails", "items"])
def test_thread_views_do_not_expose_card_data_for_excluded_members(view):
    deps = setup()
    deps.read.cards = {
        1: ports.ThreadCard(
            "납품 협의", ((99, "제외 메일 안내", "request"),), (_card_item(99, text="제외 메일 항목"),), 0
        )
    }
    text, ledger = _thread_result(deps, view=view)

    assert "제외 메일" not in text
    assert ledger.get(1).mail_ids == (1,)
    assert all(ledger.get(n).mail_id != 99 for n in ledger.numbers)
    if view == "overview":
        assert "요청 0" in text


def test_thread_view_enum_is_available_in_standard_json_and_cli_tool_arguments():
    spec = next(t for t in MAIN_TOOLS if t.name == "thread_status")
    view = {"type": "string", "enum": ["overview", "mails", "items"], "default": "overview"}
    assert spec.native()["function"]["parameters"]["properties"]["view"] == view
    call = {"tool": "thread_status", "args": {"id": "mail:1", "view": "items"}}
    json_call = parse_json_call(json.dumps(call))[0]
    cli_call = parse_cli_calls(json.dumps({"calls": [{**call, "args": json.dumps(call["args"])}]}))[0]
    for cli, parsed_call in ((False, json_call), (True, cli_call)):
        advertised = json_instruction((spec,), cli=cli).splitlines()[1]
        assert json.loads(advertised)[0]["parameters"]["properties"]["view"] == view
        assert parsed_call.args == call["args"]
        validate_call(parsed_call)


def test_thread_without_card_shows_compact_overview():
    text, ledger = _thread_result(setup())
    assert text.splitlines() == [
        DATA_BANNER,
        "스레드 [1] thread:1 | 납품 일정 1 | 참여: 담당자 | 기간 2026-11-01 | 1통",
        f"마지막 [2] {mail_line(row_header(row()), thread_id=1)} 요약(안내용): 안내용 요약",
        "항목: 카드 없음",
        "메일 1통 — 메일 줄은 view=mails",
        "관련 스레드 없음",
    ]
    assert ledger.numbers == {1, 2}


@pytest.mark.parametrize(
    "name,args",
    [
        ("list_mails", {"date_from": "2026-09-01"}),
        ("semantic_search", {"query": "x", "date_to": "2026-09-01"}),
        ("count_mails", {}),
        ("explore", {"task": "x", "mail_id": 1}),
        ("explore", {"task": "x", "start_from": [True]}),
        ("explore", {"task": "x", "mail_ids": ["mail:1"]}),
        ("explore", {"task": "x", "start_from": [1, 2, 3, 4, 5, 6]}),
        ("list_mails", {"order": "bad"}),
        ("find_attachment", {"name": ""}),
        ("find_attachment", {"name": "x", "order": "bad"}),
        ("semantic_search", {"query": "x", "in_attachments": "no"}),
    ],
)
def test_invalid_arguments_never_reach_ports(name, args):
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool(name, **args))
    assert "올바르지" in text
    assert not ledger.numbers and not deps.search.calls


@pytest.mark.parametrize("args", [{}, {"start_from": []}])
def test_explore_accepts_no_start_mail(args):
    deps = setup(tool("report", quotes=[], note=""))
    Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("explore", task="찾기", **args))
    assert "sh의 find나 grep" in deps.llm.calls[0][1][0].text


def test_explore_returns_cleaned_note_after_evidence():
    deps = setup(
        tool("sh", command="cat mails/2026-11/m-000001.md"),
        tool(
            "report",
            quotes=[{"source": 2, "quote": BODY}, {"source": 1, "quote": "받는 사람: 나 <me@x>"}],
            note="  머리글과 본문을\n\t 확인했습니다.  ",
        ),
    )
    ledger = Ledger()

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert ledger.numbers == {1, 2}
    evidence = "\n".join(tools.evidence_lines(ledger, (1, 2)))
    assert text == (
        f"{DATA_BANNER}\n{evidence}\n"
        "읽기·탐색 메모(근거 아님, 인용하지 않음): 머리글과 본문을 확인했습니다.\n"
        "다시 검색 사용: 0"
    )


def test_explore_returns_note_after_empty_evidence_and_search_conditions():
    deps = setup(tool("report", quotes=[], note="다른 달은 확인하지 못했습니다."))
    ledger = Ledger()
    ledger.record_search({"tool": "find_attachment", "name": "합성 파일"})

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert not ledger.numbers
    assert text == (
        f"{DATA_BANNER}\n"
        '근거 없음. 찾아본 조건: [{"tool": "find_attachment", "name": "합성 파일"}]\n'
        "읽기·탐색 메모(근거 아님, 인용하지 않음): 다른 달은 확인하지 못했습니다.\n"
        "다시 검색 사용: 0"
    )


@pytest.mark.parametrize("note", ["", " \n\t "])
def test_explore_without_note_keeps_output(note):
    deps = setup(tool("report", quotes=[], note=note))
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert text == f"{DATA_BANNER}\n근거 없음. 찾아본 조건: []\n다시 검색 사용: 0"


def test_explore_keeps_entire_note_when_evidence_fills_output():
    note = "메" * (NOTE_CHARS - 1) + "끝"
    deps = setup(
        tool("find_attachment", name="보고서"),
        tool("report", quotes=[], note=note + "한도 밖"),
    )
    deps.read.mails = {i: MailText(replace(row(i), subject="제" * 300), (), "", ()) for i in range(1, 13)}
    ledger = Ledger()

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert len(ledger.numbers) == 13
    assert len(text) == TOOL_RESULT_CHARS
    assert text.startswith(f"{DATA_BANNER}\n조회 조건 [1]")
    assert text.endswith(f"\n읽기·탐색 메모(근거 아님, 인용하지 않음): {note}\n다시 검색 사용: 0")


def test_find_attachment_registers_query_with_matched_files():
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_attachment", name="보고서"))
    assert "첨부: 보고서.docx" in text
    query = ledger.get(1)
    assert query.kind == "query" and query.tool == "find_attachment"
    assert query.conditions == {
        "name": "보고서",
        "order": "oldest",
        "match": "substring",
        "matched_files": ["보고서.docx"],
        "files": [
            {
                "blob_hash": "report",
                "name": "보고서.docx",
                "ordinal": None,
                "total": None,
                "is_latest": None,
                "first_mail_id": 1,
                "mail_count": 1,
            }
        ],
    }
    assert query.mail_ids == (1,)
    assert deps.read.attachment_calls == [("보고서", False, 20)]
    assert "비슷한 이름" not in text


def test_find_attachment_marks_similar_names():
    """이름 벡터(③)로 찾은 줄에는 "비슷한 이름"을 붙이고 조건에 단계를 남긴다."""
    deps = setup()
    deps.read.attachment_match = "similar"
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_attachment", name="보고 자료"))
    assert "첨부: 보고서.docx (비슷한 이름)" in text
    assert ledger.get(1).conditions["match"] == "similar"


def _attachment_result(files, *, match="substring"):
    from mailmgr.features.qa.ports import AttachmentMatches

    deps = setup()
    mails = {r.mail_id: r for f in files for r in f.mails}
    deps.read.mails_with_attachment = lambda *args, **kwargs: AttachmentMatches(
        tuple((r, tuple(f.name for f in files if r in f.mails)) for r in mails.values()),
        match,
        tuple(files),
    )
    return deps


def _versioned_file(total=3):
    from mailmgr.features.qa.ports import AttachmentFile, FileVersion

    versions = tuple(
        FileVersion(f"h{i}", f"설계_v{i}.pdf", i, total, i == total, row(i)) for i in range(1, total + 1)
    )
    return AttachmentFile("h1", "설계_v1.pdf", row(1), (row(1), row(2)), versions[0], versions[1:])


def _find_files(files, *, match="substring"):
    ledger = Ledger()
    text = Executor(_attachment_result(files, match=match), ledger, Budget(), lambda: None).execute(
        tool("find_attachment", name="설계")
    )
    return text, ledger


def test_find_attachment_shows_version_latest_and_at_most_five_other_versions():
    file = _versioned_file(8)
    text, _ = _find_files([file])
    assert "판 1/8" in text and text.count("다른 판:") == 5
    latest = replace(
        file, blob_hash="h8", name="설계_v8.pdf", version=file.others[-1], others=(file.version,)
    )
    text, _ = _find_files([latest])
    assert "판 8/8 최신판" in text and "다른 판: 설계_v1.pdf 판 1/8" in text


def test_find_attachment_without_family_has_no_version_text():
    file = replace(_versioned_file(), version=None, others=())
    text, _ = _find_files([file])
    assert "첨부: 설계_v1.pdf" in text and "처음 [" in text and "다시 실림 [" in text
    assert "판 " not in text and "최신판" not in text and "다른 판:" not in text


def test_find_attachment_query_evidence_carries_files_and_versions():
    file = _versioned_file()
    _, ledger = _find_files([file])
    query = ledger.get(1)
    assert query.mail_ids == (1, 2) and query.count == 2
    assert query.conditions["files"] == [
        dict(
            blob_hash="h1",
            name="설계_v1.pdf",
            ordinal=1,
            total=3,
            is_latest=False,
            first_mail_id=1,
            mail_count=2,
        )
    ]
    many = [replace(file, blob_hash=f"hash{i}") for i in range(30)]
    _, ledger = _find_files(many)
    assert len(ledger.get(1).conditions["files"]) == 20


def test_find_attachment_overflow_drops_other_versions_first():
    file = replace(_versioned_file(6), name="가" * 150)
    others = tuple(replace(v, name="나" * 700) for v in file.others)
    file = replace(file, others=others, mails=tuple(row(i) for i in range(1, 10)))
    text, _ = _find_files([file])
    assert len(text) <= TOOL_RESULT_CHARS and "외 " in text
    assert text.count("다른 판:") < 5
    assert "다시 실림 [3], [4], [5], [6], [7], [8], [9], [10]" in text
    # 다른 판을 모두 뺀 다음에도 넘치면 재첨부 번호, 마지막으로 뒤쪽 파일을 뺀다.
    huge = replace(file, name="다" * 2400, others=(), mails=tuple(row(i) for i in range(1, 201)))
    text, _ = _find_files([huge])
    assert len(text) <= TOOL_RESULT_CHARS and "첨부: " + "다" * 100 in text and "외 " in text
    tail = replace(file, blob_hash="tail", name="라" * 1000, others=(), mails=(row(201),))
    text, _ = _find_files([huge, tail])
    assert "다" * 100 in text and "라" * 100 not in text and "외 " in text


def test_first_mail_outside_limit_is_registered_and_cited_by_number(qa_store):
    from mailmgr.app.qa_read import QaReader

    from .conftest import add_file, add_mail

    conn = qa_store.writer
    for mid in (1, 2):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z")
        add_file(conn, mid)
    deps = replace(setup(), read=QaReader(conn, qa_store.data_dir, qa_store.config))
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("find_attachment", name="문서", order="newest", limit=1)
    )
    assert ledger.get(1).mail_ids == (2,) and ledger.get(1).count == 1
    first = next(ledger.get(n) for n in ledger.numbers if ledger.get(n).mail_id == 1)
    assert first.kind == "meta" and f"처음 [{first.number}]" in text
    assert "mail:1" in text and "2026-11-01" in text and "보낸 사람" in text
    assert "다시 실림 [" in text


def test_first_mail_metadata_keeps_sent_date_when_already_registered_as_repost():
    from mailmgr.features.qa.ports import AttachmentFile

    received = replace(row(2), date="2026-11-30")
    first = replace(row(2), date="2026-11-02")
    text, ledger = _find_files(
        [
            AttachmentFile("a", "설계.pdf", row(1), (row(1), received)),
            AttachmentFile("b", "예산.pdf", first, (received,)),
        ]
    )
    line = next(line for line in text.splitlines() if "첨부: 예산.pdf" in line)
    number = int(line.split("처음 [")[1].split("]")[0])
    assert ledger.get(number).header["date"] == "2026-11-02"


def test_similar_name_match_still_marked():
    text, ledger = _find_files([_versioned_file()], match="similar")
    assert "(비슷한 이름)" in text and ledger.get(1).conditions["match"] == "similar"


def _with_images(deps, count, *, attachment=True):
    images = tuple(
        FileRef(f"h{i}", i, f"그림{i}.png", "image", True, f"설명 {i}") for i in range(1, count + 1)
    )
    files = (*images, FileRef("doc", 99, "문서.pdf", "attachment", True, None)) if attachment else images
    deps.read.mails[1] = replace(deps.read.mails[1], files=files)
    return images


def _answer(text, status="done"):
    return LlmResult(text, 1, "fake", "fake", status=status)


def test_ask_image_registers_answers_and_skips_not_in_image():
    deps = setup(_answer("이미지 1: 가장 높은 막대는 빨간색이다.\n이미지 2: '이 이미지에 없음'."))
    _with_images(deps, 3)
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("ask_image", mail_id=1, question="가장 높은 막대의 색은?"))
    assert text.startswith(DATA_BANNER + "\n") and len(text) <= TOOL_RESULT_CHARS
    assert "[1] 그림1.png: 가장 높은 막대는 빨간색이다." in text
    assert "그림2.png: 이 이미지에 없음" in text and "그림3.png: 확인하지 못함" in text
    assert ledger.numbers == {1}
    evidence = ledger.get(1)
    assert (evidence.kind, evidence.owner_kind, evidence.part) == ("passage", "image", "image_answer")
    assert (evidence.mail_id, evidence.blob_hash, evidence.attachment_id) == (1, "h1", 1)
    assert evidence.text == "가장 높은 막대는 빨간색이다." and evidence.header["mail_id"] == 1
    assert evidence.question == "가장 높은 막대의 색은?"
    image = ledger.image(1)
    assert (image.mail_id, image.blob_hash) == (1, "h1")
    # 문서 첨부는 묻지 않는다. 메시지는 질문 글과 PNG 데이터 URL이다.
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_image"]
    content = deps.llm.calls[0][1][0].content
    assert content[0] == {"type": "text", "text": "가장 높은 막대의 색은?"}
    assert [part["text"] for part in content[1::2]] == ["이미지 1", "이미지 2", "이미지 3"]
    assert all(part["image_url"]["url"].startswith("data:image/png;base64,") for part in content[2::2])
    assert executor.steps[-1]["tool"] == "ask_image"
    # 과정 기록에는 고친 꼴(mail:번호)로 남는다.
    assert executor.steps[-1]["conditions"] == {"mail_id": "mail:1", "question": "가장 높은 막대의 색은?"}


def test_ask_image_asks_at_most_five_images():
    deps = setup(_answer("\n".join(f"이미지 {i}: 답 {i}" for i in range(1, 6))))
    _with_images(deps, 7, attachment=False)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="색은?")
    )
    assert len(deps.llm.calls) == 1
    assert [h for _, h in deps.read.png_calls] == ["h1", "h2", "h3", "h4", "h5"]
    assert "그림6.png" not in text and len(ledger.numbers) == 5


@pytest.mark.parametrize("failure", [RuntimeError("boom"), _answer("x", status="failed")])
def test_ask_image_call_failure_marks_all_images(failure):
    deps = setup(failure)
    _with_images(deps, 3)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="눈금은?")
    )
    assert "그림1.png: 확인하지 못함" in text and "그림2.png: 확인하지 못함" in text
    assert "그림3.png: 확인하지 못함" in text
    assert len(deps.llm.calls) == 1 and not ledger.numbers


def test_ask_image_skips_broken_image_and_keeps_evidence_on_correct_file(monkeypatch):
    deps = setup(_answer("이미지 1: 눈금은 5 단위다.\n이미지 2 - 형식 오류"))
    _with_images(deps, 3)
    read = deps.read.image_png
    monkeypatch.setattr(
        deps.read, "image_png", lambda mid, digest: None if digest == "h1" else read(mid, digest)
    )
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="눈금은?")
    )
    assert "그림1.png: 확인하지 못함" in text and "그림3.png: 확인하지 못함" in text
    assert "[1] 그림2.png: 눈금은 5 단위다." in text
    assert ledger.numbers == {1} and ledger.get(1).blob_hash == "h2"
    assert len(deps.llm.calls[0][1][0].content) == 5


def test_ask_image_cancellation_is_not_swallowed():
    deps = setup(InterruptedError("stopped"))
    _with_images(deps, 2)
    with pytest.raises(InterruptedError):
        Executor(deps, Ledger(), Budget(), lambda: None).execute(
            tool("ask_image", mail_id=1, question="색은?")
        )


def test_ask_image_without_content_images():
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=2, question="색은?")
    )
    assert "내용 이미지 없음" in text and not deps.llm.calls and not ledger.numbers


@pytest.mark.parametrize(
    "args",
    [
        {"mail_id": 1},
        {"question": "색은?"},
        {"mail_id": 0, "question": "색은?"},
        {"mail_id": 1, "question": ""},
        {"mail_id": 1, "question": "가" * 301},
        {"mail_id": "EG250A", "question": "색은?"},
        {"mail_id": 1, "question": "색은?", "extra": True},
    ],
)
def test_ask_image_invalid_arguments_never_reach_ports(args):
    deps = setup()
    _with_images(deps, 1)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("ask_image", **args))
    assert "올바르지" in text
    assert not deps.llm.calls and not getattr(deps.read, "png_calls", [])


def test_qa_image_stage_defaults():
    from mailmgr.core.llm.defaults import default_stages

    stage = default_stages()["qa_image"]
    assert (stage.endpoint, stage.model) == ("ollama", "qwen3-vl:8b-instruct")
    assert (stage.max_tokens, stage.timeout, stage.num_ctx, stage.retries) == (1024, 60, 8192, 1)
    assert stage.thinking is False and stage.response_format is None
    assert "이 이미지에 없음" in (stage.system_prompt or "")


def test_main_tools_other_than_sh_keep_their_baseline_schemas():
    from hashlib import sha256

    # 기준 aaee172에서 grep을 제외하면 두 모드의 나머지 도구 이름·설명·인자가 같아야 한다.
    # 2026-11-27 거르기 도구(목록 조건 확장, digest_period, find_people)로 의도해 바꿨다.
    # 2026-11-27 count_mails를 list_mails의 limit 0으로 합치고 folders·state를 뺐다.
    # 2026-11-28 sql_search를 없애고 list_mails에 subject·mail_ids·show·group_by를 더했다.
    # 2026-11-28 list_mails의 participant를 recipient로 바꾸고 sender·recipient에 인자 설명을 붙였다.
    # 2026-11-28 to_me·direction을 없애고 sender·recipient(To)·cc의 me·! 값으로 옮겼다.
    # 2026-11-28 '배포 목록으로 받은 메일'을 '내가 받는 사람·참조에 없는 받은 메일'로 고쳐 적었다.
    # 2026-11-28 list_mails limit 최대를 50에서 20으로 줄였다.
    # 2026-11-28 list_mails의 limit(수만 세기 포함)을 없앴다.
    # 2026-11-28 list_mails의 날짜·첨부·순서·쪽 인자에 설명을 붙이고 recipient·domains 설명을 보탰다.
    # 2026-11-28 list_mails 설명을 예시·AND/OR 규칙으로 다시 쓰고 사람 인자의 !를 '뺀다'로 풀어 적었다.
    # 2026-11-28 요약 안내를 '각 메일 목록은 요약을 포함하며 근거는 원문을 참고한다'로 바꿨다(사용자 문구).
    # 2026-11-28 list_mails 설명에서 인자 설명과 겹치는 글(offset·group_by·OR)을 빼고 예시·쓰는 법만 남겼다.
    # 2026-11-28 list_mails 인자 설명을 보강했다(시작·끝날, 대소문자 무시, false, 도메인 전체, 값별 뜻).
    # 2026-11-28 list_mails 설명의 예를 쓰임새 셋과 그 인자 값으로 줄였다.
    # 2026-11-28 날짜 도구 셋의 date_from·date_to를 period 하나로 합쳤다(달력·상대 기간·날짜 범위).
    # 2026-11-28 recipient=me를 받은 메일 전부로 넓히고 to_me(To에 나)를 더했다. sender의 !me는 안내로 돌린다.
    # 2026-11-28 cc를 없애고 !를 NOT(조건에 맞는 메일 중 그 사람을 뺀다)으로 설명했다. !me 안내도 없앴다.
    # 2026-11-28 참·거짓 to_me를 사람 인자 to(받는 사람 To 칸, me·! 같은 모양)로 바꿨다.
    # 2026-11-28 list_mails 설명의 ! 예시를 받는 사람 쪽(참조로만 들어간 메일)으로 바꿨다.
    # 2026-11-28 find_people을 주소록(기관·부서·직함·관련 스레드)으로 바꿨다.
    # 2026-11-28 사람 인자 설명에 완전한 주소 정확 일치를 적었다.
    # 2026-11-28 메일 번호 인자가 mail:번호·thread:번호를 받는다(thread_status 인자 이름 id).
    # 2026-11-29 semantic_search 사람 조건·첨부 기본값·설명을 바꾸고 variants를 없앴다.
    # 2026-11-29 explore 인자에 설명을 넣고 mail_ids를 start_from으로 바꿨다.
    # 2026-11-29 list_mails의 mail_ids를 없앴다.
    # 2026-11-29 find_people 설명의 주소 쓰임을 다른 도구의 사람 조건으로 넓히고 '나' 줄 문장을 뺐다.
    # 2026-11-29 find_people의 limit 인자를 없앴다(늘 최대 10명).
    hashes = []
    for specs in (tools.MAIN_TOOLS, tools.DIRECT_TOOLS):
        names = {spec.name for spec in specs}
        assert "sh" in names and "grep" not in names
        snapshot = json.dumps([spec.native() for spec in specs if spec.name != "sh"], sort_keys=True)
        hashes.append(sha256(snapshot.encode()).hexdigest())
    assert hashes == [
        "36ffed914937c171ab1d867336eae3b25e9c13df68c5289e92eb3953ad631ee6",
        "4694d010ee4f9c79434b8f083bb65f397830f7f282619cde6a146366f24d58cb",
    ]


@pytest.mark.parametrize("value", [["mail:3"], ["thread:7"]])
def test_list_mails_no_longer_takes_mail_ids(value):
    # 2026-11-29 사용자 결정: 끔 측정 3회 55번 중 3번만 쓰였고 sh로 메일 머리글을 볼 수 있어 뺐다.
    assert "mail_ids" not in next(t for t in MAIN_TOOLS if t.name == "list_mails").parameters["properties"]
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("list_mails", mail_ids=value))
    assert "올바르지" in text and not getattr(deps.read, "queries", []) and not ledger.numbers


def test_ask_image_needs_a_mail_ref():
    deps = setup(_answer("이미지 1: 빨간색"))
    _with_images(deps, 1)
    executor = Executor(deps, Ledger(), Budget(), lambda: None)
    assert "mail:" in executor.execute(tool("ask_image", mail_id="thread:1", question="색은?"))
    assert not deps.llm.calls
    assert "[1] 그림1.png: 빨간색" in executor.execute(tool("ask_image", mail_id="mail:1", question="색은?"))


def test_explore_thread_hint_starts_from_the_latest_mail(monkeypatch):
    from mailmgr.features.qa import tools as tools_module

    deps = setup()
    seen = []

    def spy(**kwargs):
        seen.append(kwargs.get("mail_ids"))
        return EvidenceResult()

    monkeypatch.setattr(tools_module, "explore", spy)
    Executor(deps, Ledger(), Budget(), lambda: None).execute(
        tool("explore", task="읽기", start_from=["thread:1"])
    )
    # 스레드 번호는 그 스레드의 가장 최근 대상 메일을 출발점으로 준다.
    assert deps.read.queries[-1].thread_ids == (1,)
    assert seen == [[max(deps.read.mails)]]
