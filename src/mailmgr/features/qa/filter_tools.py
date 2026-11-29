"""거르기 도구: 사람 찾기(`find_people`)와 기간 정리 재료(`digest_period`).

결과 글은 머리 표지 없이 돌려주고 실행기가 표지를 붙여 자른다. `fits`는 표지까지 넣은 길이 검사다.
"""

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.digest import opening_sentence, parse_rank
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.people import ContactRecord, query_tokens
from mailmgr.features.qa.domain.refs import thread_ref
from mailmgr.features.qa.explore import DATA_BANNER
from mailmgr.features.qa.ports import Deps, MailRow, PeriodThread, ThreadMember, ThreadStatus
from mailmgr.features.qa.report import row_header
from mailmgr.features.qa.thread_view import VerifiedCardItem, card_items, day

PEOPLE_LIMIT = 10  # 늘 최대 10명(2026-11-29 사용자 결정, limit 인자 없음)
PEOPLE_CHARS = 1500  # 사람 찾기 결과 글 한도(표지 제외). 도구 결과 한도 3,000자보다 짧게 둔다
DIGEST_LIMIT = 8
DIGEST_CANDIDATES = 60
DIGEST_MAILS = 3
DIGEST_ITEMS = 2
RANK_SUMMARY_CHARS = 80


def _contact_line(record: ContactRecord) -> str:
    """`이름 <주소> · 기관 · 부서 · 직함`. 빈 칸은 뺀다(서명 원문·날짜·통수는 보이지 않는다)."""
    values = [
        f"{value}(이전 {record.previous[name]})" if name in record.previous else value
        for name, value in (("org", record.org), ("dept", record.dept), ("title", record.title))
        if value
    ]
    return " · ".join([f"{record.name} <{record.address}>", *values])


def _thread_lines(record: ContactRecord) -> list[str]:
    lines = []
    if record.recent_thread:
        lines.append(f"   최근 보낸 스레드: thread:{record.recent_thread[0]} {record.recent_thread[1]}")
    if record.busiest_thread:
        lines.append(
            f"   가장 많이 보낸 스레드: thread:{record.busiest_thread[0]} {record.busiest_thread[1]}"
        )
    return lines


PEOPLE_COLUMNS = [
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


def find_people(
    deps: Deps, ledger: Ledger, query: str, fits: Callable[[str], bool]
) -> tuple[str, dict[str, object]]:
    conditions: dict[str, object] = {"query": query}
    ledger.record_search(dict(tool="find_people", **conditions))
    me = deps.read.identity()
    # 나는 목록에서만 뺀다. 내 소속은 메인 첫 메시지에 있다(2026-11-29 사용자 결정, "나:" 줄 없음).
    shown, _ = deps.read.contacts(query, PEOPLE_LIMIT, exclude=me.addresses)

    blocks: list[list[str]] = []
    rows: list[list[object]] = []
    evidences: list[list[int]] = []
    for i, record in enumerate(shown, 1):
        blocks.append([f"{i}. {_contact_line(record)}", *_thread_lines(record)])
        evidence = list(dict.fromkeys(record.evidence.values()))
        evidences.append(evidence)
        rows.append(
            [
                record.name,
                record.address,
                record.org,
                record.dept,
                record.title,
                evidence[0] if evidence else None,
                record.recent_thread[0] if record.recent_thread else None,
                record.busiest_thread[0] if record.busiest_thread else None,
                dict(record.previous) or None,
            ]
        )
    # 기관 이름이 서명에 없거나(영문 서명 등) 도메인이 바뀐 때: 그 이름이 나온 메일의 바깥 도메인을 늘 알린다.
    own_domains = tuple(sorted({a.rpartition("@")[2].lower() for a in me.addresses if "@" in a}))
    mentioned = deps.read.mention_domains(query_tokens(query), exclude=own_domains)
    mention_lines = []
    if mentioned:
        conditions["mention_domains"] = [[d, n] for d, n in mentioned]
        mention_lines.append(
            "제목·본문에 이 말이 나온 메일의 바깥 도메인: " + ", ".join(f"{d} {n}통" for d, n in mentioned)
        )
    # 장부 번호는 등록 전에 정해져 있어, 글 길이로 사람을 먼저 뺀 뒤 보인 사람만 등록한다.
    n = ledger.next_number

    def render(count: int, bare: int) -> str:
        # 후보는 키워드·벡터 상위를 합친 순위 목록이라 전체 인원은 보이지 않는다(2026-11-29 사용자 결정).
        if not shown:
            head = f'조회 조건 [{n}]: 사람 찾기 "{query}" · 맞는 사람 없음'
        else:
            head = f'조회 조건 [{n}]: 사람 찾기 "{query}" · 가까운 순 {count}명'
        domains = Counter(r.address.split("@")[-1] for r in shown[:count])
        domain_lines = (
            ["도메인: " + ", ".join(f"{d} {c}명" for d, c in domains.most_common())] if domains else []
        )
        # 뒤 bare명은 사람 줄만 보이고 스레드 줄을 뺀다.
        people = (x for i, b in enumerate(blocks[:count]) for x in (b[:1] if i >= count - bare else b))
        return "\n".join([head, *people, *domain_lines, *mention_lines])

    def ok(text: str) -> bool:
        return len(text) <= PEOPLE_CHARS and fits(text)

    # 결과가 넘치면 뒷사람부터 스레드 줄을 빼고(2026-11-29 사용자 결정), 모두 빼도 넘칠 때만 뒤 사람을 뺀다.
    count, bare = len(blocks), 0
    while count and not ok(render(count, bare)):
        if bare < count:
            bare += 1
        else:
            count, bare = count - 1, 0
    if count and bare:
        # 장부 행도 보인 것과 맞춘다: 스레드 줄을 뺀 사람은 스레드 칸을 비운다.
        thread_cols = (PEOPLE_COLUMNS.index("recent_thread"), PEOPLE_COLUMNS.index("busiest_thread"))
        for row in rows[count - bare : count]:
            for col in thread_cols:
                row[col] = None
    mail_ids = list(dict.fromkeys(m for evidence in evidences[:count] for m in evidence))
    conditions.update(columns=PEOPLE_COLUMNS, rows=rows[:count])
    ledger.add_query("find_people", conditions, count, mail_ids=mail_ids, label="사람 찾기")
    return render(count, bare), conditions


@dataclass
class _Line:
    row: MailRow
    sentence: str | None
    body: str


@dataclass
class _Block:
    thread: PeriodThread
    rows: list[MailRow]  # 기간 안 메일, 보낸 순서
    lines: list[_Line]  # 기간 안 최근 메일부터
    items: list[VerifiedCardItem]


def _rank_line(deps: Deps, n: int, thread: PeriodThread) -> dict[str, object]:
    """고르기 입력 한 줄. 카드 요약·메일 요약은 고르기에만 쓰고 메인에는 보이지 않는다."""
    rows = sorted(deps.read.rows(thread.mail_ids), key=lambda r: (r.date or "", r.mail_id))
    card = deps.read.thread_card(thread.thread_id) if thread.thread_id is not None else None
    in_period = set(thread.mail_ids)
    kinds = Counter(i.kind for i in card.items if i.mail_id in in_period) if card is not None else Counter()
    senders = list(dict.fromkeys(r.sender_name or r.sender_address or "" for r in reversed(rows)))[:3]
    summary = (card.summary if card is not None else "") or (rows[-1].summary if rows else "") or ""
    return dict(
        n=n,
        subject=(rows[-1].subject if rows else "")[:120],
        mails=len(thread.mail_ids),
        to_me=thread.to_me,
        senders=[s for s in senders if s],
        items=dict(kinds),
        summary=" ".join(summary.split())[:RANK_SUMMARY_CHARS],
    )


def _rank(
    deps: Deps, question: str, candidates: list[PeriodThread], limit: int, time_left: Callable[[], float]
) -> list[int] | None:
    """질문에 맞는 후보 번호(1부터)를 중요한 순서로. 실패하면 None."""
    payload = {
        "question": question,
        "limit": limit,
        "threads": [_rank_line(deps, n, t) for n, t in enumerate(candidates, 1)],
    }
    message = DATA_BANNER + "\n" + json.dumps(payload, ensure_ascii=False)
    try:
        result = deps.llm.call(
            "qa_digest_rank",
            [HumanMessage(message)],
            validate=lambda text: parse_rank(text, len(candidates)),
            time_left=time_left(),
        )
        if result.status != "done":
            return None
        picked = parse_rank(result.text, len(candidates))[:limit]
    except Exception:
        return None
    return picked or None


def _block(deps: Deps, thread: PeriodThread, check_cancel: Callable[[], None]) -> _Block | None:
    rows = deps.read.thread_of(thread.mail_ids[-1])
    in_period = set(thread.mail_ids)
    period_rows = [r for r in rows if r.mail_id in in_period] or deps.read.rows(thread.mail_ids)
    period_rows = sorted(period_rows, key=lambda r: (r.date or "", r.mail_id))
    if not period_rows:
        return None
    lines = []
    for row in reversed(period_rows[-DIGEST_MAILS:]):
        text = deps.read.mail_text(row.mail_id)
        body = (text.new_body if text and text.new_body is not None else text.body if text else "") or ""
        lines.append(_Line(row, opening_sentence(body), body))
    card = deps.read.thread_card(thread.thread_id) if thread.thread_id is not None else None
    items: list[VerifiedCardItem] = []
    if card is not None:
        # 기간 안 메일의 항목만 원문과 다시 대조한다(기간 밖 메일 본문은 읽지 않는다).
        card = replace(card, items=tuple(i for i in card.items if i.mail_id in in_period))
        status = ThreadStatus(tuple(ThreadMember(r, None) for r in rows), (), (), card)
        items = card_items(deps, status, check_cancel)[-DIGEST_ITEMS:]
    return _Block(thread, period_rows, lines, items)


def _span(rows: list[MailRow]) -> str:
    first, last = day(rows[0].date), day(rows[-1].date)
    return first if first == last else f"{first}~{last}"


def digest_period(
    deps: Deps,
    ledger: Ledger,
    args: dict[str, object],
    fits: Callable[[str], bool],
    check_cancel: Callable[[], None],
    time_left: Callable[[], float] = lambda: 60.0,
) -> tuple[str, dict[str, object]]:
    date_from, date_to = str(args["date_from"]), str(args["date_to"])
    include = bool(args.get("include_record_only", False))
    limit = int(args.get("limit", DIGEST_LIMIT))  # type: ignore[call-overload]
    question = " ".join(str(args.get("question") or "").split())
    topic = " ".join(str(args.get("topic") or "").split())
    to_me = bool(args.get("to_me", False))
    conditions: dict[str, object] = {
        "date_from": date_from,
        "date_to": date_to,
        "include_record_only": include,
    }
    conditions.update({k: v for k, v in (("question", question), ("topic", topic), ("to_me", to_me)) if v})
    ledger.record_search(dict(tool="digest_period", **conditions))
    found = deps.read.period_threads(
        date_from, date_to, include_record_only=include, candidates=100_000, keywords=query_tokens(topic)
    )
    notes: list[str] = []
    if found.keyword_hits == 0:
        notes.append("주제 낱말에 맞는 메일이 없어 기간 전체에서 고름")
    pool, total = list(found.threads), found.total
    if to_me:
        mine = [t for t in pool if t.to_me]
        if mine:
            pool, total = mine, len(mine)
        else:
            notes.append("나에게 직접 온 메일이 있는 스레드가 없어 기간 전체에서 고름")
    candidates = pool[:DIGEST_CANDIDATES]
    ranking = bool(question) and len(candidates) > limit
    picked = _rank(deps, question, candidates, limit, time_left) if ranking else None
    check_cancel()
    if picked is not None:
        method, chosen = "llm", [candidates[n - 1] for n in picked]
    else:
        method, chosen = "score", candidates[:limit]
    conditions.update(candidates=len(candidates), method=method)

    blocks = []
    for thread in chosen:
        check_cancel()
        if (block := _block(deps, thread, check_cancel)) is not None:
            blocks.append(block)

    def head(q: int | str) -> str:
        noise = f"(기록 전용만 있는 스레드 {found.record_only}개 뺌)" if found.record_only else ""
        parts = [f"기간 정리 [{q}]: {date_from}~{date_to}", f"스레드 {total}개{noise}"]
        if total > len(candidates):
            parts.append(f"후보 {total}개 중 {len(candidates)}개만 검토(기간·주제를 좁히면 더 정확)")
        how = (
            "질문 기준으로 고름"
            if method == "llm"
            else "점수 순으로 보임" + ("(고르기 실패)" if ranking else "")
        )
        parts.append(f"후보 {len(candidates)}개 중 {len(blocks)}개를 {how}")
        return " · ".join([*parts, *notes])

    def render(number: Callable[[], str], hint: bool) -> list[str]:
        lines = [head(number())]
        for block in blocks:
            mine = f"(나에게 직접 {block.thread.to_me})" if block.thread.to_me else ""
            subject = block.rows[-1].subject[:120]
            tid = block.thread.thread_id
            subject = f"{thread_ref(tid)} {subject}" if tid is not None else subject
            lines.append(f"{subject} | 이 기간 {len(block.thread.mail_ids)}통{mine} | {_span(block.rows)}")
            for line in block.lines:
                who = line.row.sender_name or line.row.sender_address or ""
                text = f": {line.sentence}" if line.sentence else " (본문 첫 문장 없음)"
                lines.append(f"  [{number()}] {day(line.row.date)} {who}{text}")
            lines.extend(f"  [{number()}] {item.display}" for item in block.items)
        if len(pool) > len(blocks):
            lines.append(f"외 {len(pool) - len(blocks)}개 스레드")
        if hint:
            lines.append("자세한 내용은 thread_status(view=mails)·explore로 원문을 읽는다")
        return lines

    # 넘치면 항목 → 둘째·셋째 메일 줄 → 뒤 스레드 순으로 뺀다. 번호 자리는 넉넉히 잡고 잰다.
    while not fits("\n".join(render(lambda: "0000", False))):
        with_items = [b for b in blocks if b.items]
        with_lines = [b for b in blocks if len(b.lines) > 1]
        if with_items:
            with_items[-1].items.pop(0)
        elif with_lines:
            with_lines[-1].lines.pop()
        elif blocks:
            blocks.pop()
        else:
            break
    hint = fits("\n".join(render(lambda: "0000", True)))

    mail_ids = sorted({mid for b in blocks for mid in b.thread.mail_ids})
    q = ledger.add_query("digest_period", conditions, total, mail_ids=mail_ids, label="기간 정리")
    numbers: list[int] = [q]
    for block in blocks:
        for line in block.lines:
            header = row_header(line.row)
            number = (
                ledger.add_passage(line.row.mail_id, line.body, line.sentence, header=header)
                if line.sentence
                else None
            )
            numbers.append(number or ledger.add_meta(line.row.mail_id, header))
        for item in block.items:
            numbers.append(
                ledger.add_passage(item.row.mail_id, item.body, item.quote, header=row_header(item.row)) or 0
            )
    it = iter(numbers)
    return "\n".join(render(lambda: str(next(it)), hint)), conditions
