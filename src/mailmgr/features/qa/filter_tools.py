"""거르기 도구: 사람 찾기(`find_people`).

결과 글은 머리 표지 없이 돌려주고 실행기가 표지를 붙여 자른다. `fits`는 표지까지 넣은 길이 검사다.
"""

from collections import Counter
from collections.abc import Callable

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.people import ContactRecord, query_tokens
from mailmgr.features.qa.ports import Deps

PEOPLE_LIMIT = 10  # 늘 최대 10명(2026-11-29 사용자 결정, limit 인자 없음)
PEOPLE_CHARS = 1500  # 사람 찾기 결과 글 한도(표지 제외). 도구 결과 한도 3,000자보다 짧게 둔다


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
