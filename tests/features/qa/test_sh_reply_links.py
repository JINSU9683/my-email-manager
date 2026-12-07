"""가상 셸 메일 머리 줄의 앞 메일·답장 경로 표시를 확인한다."""

import json
from dataclasses import replace

from langchain_core.messages import ToolMessage

from mailmgr.features.qa import explore as explore_agent
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import MailText

from .fakes import BODY, row, setup, tool


def _sh(command: str):
    return tool("sh", command=command)


def _explore(deps, ledger=None):
    return explore_agent.explore(
        "회신 관계를 확인해 주세요",
        deps=deps,
        ledger=ledger if ledger is not None else Ledger(),
        budget=Budget(),
        check_cancel=lambda: None,
    )


def _results(deps):
    return [
        json.loads(m.text.split("\n", 1)[1])
        for m in deps.llm.calls[-1][1]
        if isinstance(m, ToolMessage) and m.name == "sh"
    ]


def _setup_thread(*commands: str):
    """스레드 1에 보이는 메일 1·2·4·5, 숨은 메일 3. parents = {1: None, 2: 1, 3: 2, 4: 3, 5: 2}."""
    deps = setup(*commands, tool("report", quotes=[], note=""))
    deps.read.mails = {
        mid: MailText(
            replace(row(mid), thread_id=1, date=f"2026-11-{mid:02d}T09:00:00Z"),
            (("to", "나", "me@x"),),
            f"메일 {mid} 새 본문입니다.",
            (),
        )
        for mid in (1, 2, 4, 5)
    }
    deps.read.parents = {1: None, 2: 1, 3: 2, 4: 3, 5: 2}
    return deps


def test_cat_shows_parent_and_replies():
    deps = _setup_thread(
        _sh("cat mails/2026-11/m-000002.md"),
        _sh("cat threads/t-000001/02-m-000002.md"),
    )
    _explore(deps)
    direct, alias = _results(deps)

    for payload in (direct, alias):
        lines = payload["output"].splitlines()
        thread_idx = next(i for i, line in enumerate(lines) if line.startswith("스레드:"))
        parent_idx = next(i for i, line in enumerate(lines) if line.startswith("앞 메일:"))
        reply_idx = next(i for i, line in enumerate(lines) if line.startswith("답장:"))
        attach_idx = next(i for i, line in enumerate(lines) if line.startswith("첨부:"))
        assert thread_idx < parent_idx < reply_idx < attach_idx
        assert lines[parent_idx] == "앞 메일: mails/2026-11/m-000001.md"
        assert lines[reply_idx] == "답장: mails/2026-11/m-000004.md, mails/2026-11/m-000005.md"


def test_hidden_parent_climbs_to_visible_ancestor():
    # 메일 4는 숨은 3을 건너 2로 올라간다.
    # 메일 12는 숨은 11→숨은 10(끝까지 숨김)이라 앞 메일 줄을 뺀다.
    deps = _setup_thread(
        _sh("cat mails/2026-11/m-000004.md"),
        _sh("cat mails/2026-11/m-000012.md"),
    )
    deps.read.mails[12] = MailText(
        replace(row(12), thread_id=2, date="2026-11-12T09:00:00Z"),
        (("to", "나", "me@x"),),
        "숨은 조상 사슬 끝 메일입니다.",
        (),
    )
    deps.read.parents.update({10: None, 11: 10, 12: 11})
    deps.read.parent_threads = {3: 1, 10: 2, 11: 2}
    _explore(deps)
    out4, out12 = _results(deps)

    assert "앞 메일: mails/2026-11/m-000002.md" in out4["output"].splitlines()
    assert not any(line.startswith("앞 메일:") for line in out12["output"].splitlines())


def test_lines_omitted_when_absent():
    deps = _setup_thread(
        _sh("cat mails/2026-11/m-000001.md"),
        _sh("cat mails/2026-11/m-000004.md"),
    )
    _explore(deps)
    out1, out4 = _results(deps)
    assert not any(line.startswith("앞 메일:") for line in out1["output"].splitlines())
    assert "답장: mails/2026-11/m-000002.md" in out1["output"].splitlines()
    assert not any(line.startswith("답장:") for line in out4["output"].splitlines())

    # 스레드 없는 메일: 두 줄 모두 없고 thread_parents를 부르지 않는다.
    solo = setup(_sh("cat mails/2026-11/m-000009.md"), tool("report", quotes=[], note=""))
    solo.read.mails = {
        9: MailText(
            replace(row(9), thread_id=None, date="2026-11-09T09:00:00Z"),
            (("to", "나", "me@x"),),
            BODY,
            (),
        )
    }
    _explore(solo)
    (out9,) = _results(solo)
    lines9 = out9["output"].splitlines()
    assert not any(line.startswith(("앞 메일:", "답장:")) for line in lines9)
    assert getattr(solo.read, "thread_parents_calls", []) == []


def test_cycle_does_not_loop():
    # 1) 6↔7 둘 다 보이는 순환: 예외·무한 반복 없이 끝난다.
    both = setup(
        _sh("cat mails/2026-11/m-000006.md"),
        _sh("cat mails/2026-11/m-000007.md"),
        tool("report", quotes=[], note=""),
    )
    both.read.mails = {
        mid: MailText(
            replace(row(mid), thread_id=3, date=f"2026-11-0{mid}T09:00:00Z"),
            (("to", "나", "me@x"),),
            f"순환 메일 {mid}",
            (),
        )
        for mid in (6, 7)
    }
    both.read.parents = {6: 7, 7: 6}
    _explore(both)
    out6, out7 = _results(both)
    assert "앞 메일: mails/2026-11/m-000007.md" in out6["output"].splitlines()
    assert "앞 메일: mails/2026-11/m-000006.md" in out7["output"].splitlines()

    # 2) 7이 숨은 순환: 오르기가 6 자신으로 돌아오므로 자기 자신을 적지 않는다(두 줄 없음).
    hidden = setup(_sh("cat mails/2026-11/m-000006.md"), tool("report", quotes=[], note=""))
    hidden.read.mails = {
        6: MailText(
            replace(row(6), thread_id=3, date="2026-11-06T09:00:00Z"),
            (("to", "나", "me@x"),),
            "숨은 순환 메일 6",
            (),
        )
    }
    hidden.read.parents = {6: 7, 7: 6}
    _explore(hidden)
    (out6_hidden,) = _results(hidden)
    assert not any(line.startswith(("앞 메일:", "답장:")) for line in out6_hidden["output"].splitlines())


def test_more_than_ten_replies():
    deps = setup(_sh("cat mails/2026-11/m-000001.md"), tool("report", quotes=[], note=""))
    mails = {
        1: MailText(
            replace(row(1), thread_id=1, date="2026-11-01T00:00:00Z"), (("to", "나", "me@x"),), BODY, ()
        )
    }
    parents: dict[int, int | None] = {1: None}
    # 답장 12통을 날짜가 섞인 순서로 넣는다(12·13은 같은 날짜 → 번호순).
    reply_dates = [
        (2, "2026-11-12T00:00:00Z"),
        (3, "2026-11-02T00:00:00Z"),
        (4, "2026-11-11T00:00:00Z"),
        (5, "2026-11-03T00:00:00Z"),
        (6, "2026-11-10T00:00:00Z"),
        (7, "2026-11-04T00:00:00Z"),
        (8, "2026-11-09T00:00:00Z"),
        (9, "2026-11-05T00:00:00Z"),
        (10, "2026-11-08T00:00:00Z"),
        (11, "2026-11-06T00:00:00Z"),
        (13, "2026-11-07T00:00:00Z"),
        (12, "2026-11-07T00:00:00Z"),
    ]
    for mid, dt in reply_dates:
        mails[mid] = MailText(replace(row(mid), thread_id=1, date=dt), (("to", "나", "me@x"),), BODY, ())
        parents[mid] = 1
    deps.read.mails = mails
    deps.read.parents = parents
    _explore(deps)
    (out,) = _results(deps)

    reply_line = next(line for line in out["output"].splitlines() if line.startswith("답장:"))
    expected_ids = [3, 5, 7, 9, 11, 12, 13, 10, 8, 6]
    expected = "답장: " + ", ".join(f"mails/2026-11/m-{mid:06d}.md" for mid in expected_ids) + " 외 2통"
    assert reply_line == expected


def test_grep_finds_reply_path():
    deps = _setup_thread(_sh("grep -rl m-000001 mails"))
    _explore(deps)
    (out,) = _results(deps)
    lines = out["output"].splitlines()
    assert any(line.startswith("mails/2026-11/m-000002.md") for line in lines)


def test_header_citation_and_quote_origin_unchanged():
    quoted_line = "인용된 원문 납품 조건은 12월 5일입니다."
    new_body = "검토 후 회신드립니다."
    full_body = f"{new_body}\n\n[인용 메일]\n{quoted_line}"
    deps = setup(
        _sh("cat mails/2026-11/m-000002.md"),
        tool(
            "report",
            quotes=[
                {"source": 1, "quote": "제목: 납품 일정 2"},
                {"source": 3, "quote": quoted_line},
            ],
            note="확인",
        ),
    )
    deps.read.mails = {
        1: MailText(
            replace(row(1), thread_id=1, date="2026-11-01T09:00:00Z"), (("to", "나", "me@x"),), BODY, ()
        ),
        2: MailText(
            replace(row(2), thread_id=1, date="2026-11-02T09:00:00Z"),
            (("to", "나", "me@x"),),
            full_body,
            (),
            new_body=new_body,
        ),
        3: MailText(
            replace(row(3), thread_id=1, date="2026-11-03T09:00:00Z"), (("to", "나", "me@x"),), BODY, ()
        ),
    }
    deps.read.parents = {1: None, 2: 1, 3: 2}
    ledger = Ledger()
    result = _explore(deps, ledger)
    (cat_out,) = _results(deps)
    output_lines = cat_out["output"].splitlines()

    # 머리글 원천([원천 1])은 제목·보낸 사람·받는 사람·날짜 4줄만이고 앞 메일·답장 줄에는 원천 번호가 없다.
    assert output_lines[0].startswith("[원천 1] (머리글)")
    assert sum(line.startswith("[원천 1] ") for line in output_lines) == 1
    parent_line = next(line for line in output_lines if "앞 메일:" in line)
    reply_line = next(line for line in output_lines if "답장:" in line)
    assert not parent_line.startswith("[원천")
    assert not reply_line.startswith("[원천")
    assert "[원천 2] (본문)" in cat_out["output"]
    assert "[원천 3] (인용부)" in cat_out["output"]

    # 인용 줄의 장부 원천이 여전히 quote다.
    assert len(result.evidence) == 2
    assert ledger.get(result.evidence[0]).part == "mail_header"
    assert ledger.get(result.evidence[1]).part == "quote"
    assert ledger.get(result.evidence[1]).text == quoted_line


def test_parents_read_once_per_thread():
    deps = _setup_thread(
        _sh("cat mails/2026-11/m-000001.md"),
        _sh("cat mails/2026-11/m-000002.md"),
        _sh("cat mails/2026-11/m-000004.md"),
    )
    _explore(deps)
    assert deps.read.thread_parents_calls == [1]
