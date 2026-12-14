"""인물 카드 이력 표 계산(설계: design-docs/person-card-design.md 2절). 순수 함수다."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

_HANGUL = re.compile(r"[가-힣]")
_YM = re.compile(r"^(\d{4}-\d{2})")


@dataclass(frozen=True)
class SigPoint:
    at: str
    org: str
    dept: str
    title: str
    name: str


@dataclass(frozen=True)
class HistoryRow:
    start: str
    end: str | None
    name: str
    team: str
    title: str


def year_month(at: str | None) -> str:
    """ISO 시각에서 `YYYY-MM`을 꺼낸다. 형식이 맞지 않으면 빈 글."""
    if not at:
        return ""
    match = _YM.match(at.strip())
    return match.group(1) if match else ""


def _norm(value: str) -> str:
    return re.sub(r"[\s|]+", "", value).casefold()


def _same_value(a: str, b: str) -> bool:
    """표기만 다른 같은 값: 공백·`|`·대소문자를 무시하고 한쪽이 다른 쪽을 포함한다."""
    x, y = _norm(a), _norm(b)
    return bool(x and y) and (x in y or y in x)


def _script_diff(a: str, b: str) -> bool:
    """한글과 영문처럼 글자 종류가 다른 경우(같은 값의 번역일 수 있다)."""
    return bool(_HANGUL.search(a)) != bool(_HANGUL.search(b))


def _first_word(name: str) -> str:
    parts = name.split()
    return parts[0] if parts else ""


def _prefer_label(a: str, b: str) -> str:
    """표기가 다른 같은 값 중 더 보기 좋은 쪽(정규화 길이가 길고 `|`가 없는 쪽)을 고른다."""
    na, nb = _norm(a), _norm(b)
    if len(nb) != len(na):
        return b if len(nb) > len(na) else a
    if ("|" in a) != ("|" in b):
        return b if "|" not in b else a
    return a


def join_team(org: str, dept: str) -> str:
    """기관과 부서를 팀 하나로 합친다. 한쪽이 다른 쪽을 포함하면 더 긴 쪽만 쓴다."""
    o, d = " ".join(org.split()), " ".join(dept.split())
    if o and d:
        if _same_value(o, d):
            return _prefer_label(o, d)
        return f"{o} {d}"
    return o or d


def _fill_blanks(raw: Sequence[str]) -> list[str]:
    """빈 칸은 바로 앞 값을 이어 쓴다. 앞쪽이 비어 있으면 처음 나온 비지 않은 값으로 채운다."""
    first_non_empty = next((v for v in raw if v), "")
    if not first_non_empty:
        return ["" for _ in raw]
    out: list[str] = []
    cur = first_non_empty
    for v in raw:
        if v:
            cur = v
        out.append(cur)
    return out


def _resolve_series(raw: Sequence[str], *, first_word_only: bool = False) -> list[str]:
    """시각 순 값 목록에서 표기 차이·번역·번갈아 쓴 서명을 하나의 값으로 정리한다."""
    filled = _fill_blanks([v.strip() for v in raw])
    if not any(filled):
        return filled

    def key_of(val: str) -> str:
        return _first_word(val) if first_word_only else val

    # 1단계: 인접 구간에서 포함 관계(약칭↔전체)와 글자 종류 차이(한글↔영문)를 합친다.
    resolved = list(filled)
    run_start = 0
    for i in range(1, len(resolved)):
        prev = resolved[i - 1]
        cur = resolved[i]
        pk, ck = key_of(prev), key_of(cur)
        if _same_value(pk, ck):
            chosen = prev if first_word_only else _prefer_label(prev, cur)
            if chosen != prev:
                for j in range(run_start, i):
                    resolved[j] = chosen
            resolved[i] = chosen
        elif _script_diff(pk, ck):
            # 한글과 영문이 섞이면 한글 쪽을 유지한다.
            chosen = cur if (_HANGUL.search(ck) and not _HANGUL.search(pk)) else prev
            if chosen != prev:
                for j in range(run_start, i):
                    resolved[j] = chosen
            resolved[i] = chosen
        else:
            run_start = i

    # 2단계: 번갈아 쓴 서명(사용 구간이 겹치는 서로 다른 값)을 하나로 묶는다.
    keys = [_norm(key_of(v)) for v in resolved]
    spans: dict[str, list[int]] = {}
    latest_label: dict[str, str] = {}
    for idx, (k, val) in enumerate(zip(keys, resolved, strict=True)):
        if k not in spans:
            spans[k] = [idx, idx]
        else:
            spans[k][1] = idx
        latest_label[k] = val

    # 시작 위치 순으로 구간이 겹치면(s2 < e1) 번갈아 쓴 것으로 보고 합친다.
    ordered = sorted(spans.items(), key=lambda item: (item[1][0], item[1][1]))
    clusters: list[tuple[int, int, list[str]]] = []
    for k, (start, end) in ordered:
        if clusters and start < clusters[-1][1]:
            c_start, c_end, members = clusters[-1]
            members.append(k)
            clusters[-1] = (c_start, max(c_end, end), members)
        else:
            clusters.append((start, end, [k]))

    canonical: dict[str, str] = {}
    for _, _, members in clusters:
        # 겹친 묶음은 가장 늦게까지 쓴 값을 대표로 쓴다(주소록 3절 최신 값과 맞춘다).
        winner = max(members, key=lambda m: (spans[m][1], bool(_HANGUL.search(latest_label[m]))))
        for m in members:
            canonical[m] = latest_label[winner]

    return [canonical[k] for k in keys]


def history_rows(points: Sequence[SigPoint]) -> list[HistoryRow]:
    """서명 시점 목록으로 인물 카드 이력 표 줄을 만든다."""
    if not points:
        return []
    ordered = sorted(points, key=lambda p: p.at or "")
    names = _resolve_series([p.name for p in ordered], first_word_only=True)
    teams = _resolve_series([join_team(p.org, p.dept) for p in ordered])
    titles = _resolve_series([p.title for p in ordered])

    runs: list[tuple[str, str, str, str, str]] = []
    for p, name, team, title in zip(ordered, names, teams, titles, strict=True):
        ym = year_month(p.at)
        if runs and runs[-1][2:] == (name, team, title):
            start, end, r_name, r_team, r_title = runs[-1]
            runs[-1] = (start or ym, ym or end, r_name, r_team, r_title)
        else:
            runs.append((ym, ym, name, team, title))

    rows: list[HistoryRow] = []
    last_idx = len(runs) - 1
    for i, (start, end, name, team, title) in enumerate(runs):
        rows.append(HistoryRow(start, None if i == last_idx else (end or start), name, team, title))
    return rows
