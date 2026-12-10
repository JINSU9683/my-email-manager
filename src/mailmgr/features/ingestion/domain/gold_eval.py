"""적재 정답(`ingest_gold_v2`·`v3`)과 앱 정규화 결과를 항목별 숫자로 맞춘다(결정적, LLM 없음).

규칙과 근거는 docs/design-docs/ingest-benchmark-design.md에 둔다. 보고서에는 번호와 틀린 모양만
남기고 메일 글은 넣지 않는다.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from typing import Any

from mailmgr.features.ingestion.domain.quotes import normalize_subject, similarity

GOLD_SECTIONS = frozenset(
    {
        "schema_version",
        "release",
        "originals",
        "threads",
        "duplicates",
        "resends",
        "thread_merge_cases",
        "parser_cases",
        "complex_threads",
    }
)
SIGNATURE_MIN = 0.9
NEW_BODY_MIN = 0.95
TABLE_MIN = 0.9
RESTORE_MIN = 0.6
RESTORE_SECONDS = 120
DECORATIVE_ROLES = frozenset({"signature", "decorative"})
ITEMS = (
    "signature",
    "new_body",
    "quote_link",
    "restore",
    "subject",
    "thread",
    "duplicate",
    "attachment",
    "image",
    "table",
)


@dataclass(frozen=True)
class AppQuote:
    """앱 인용 블록 하나(본문 순서)."""

    text_md: str
    quoted_mail_id: int | None
    header_raw: str | None = None  # 저장된 인용 머리 원문(`body_block.quote_header`)


@dataclass(frozen=True)
class AppMail:
    """채점에 필요한 앱 메일 한 통의 모양(DB 어댑터가 채운다)."""

    id: int
    message_id: str | None
    is_restored: bool
    subject: str | None
    sender_name: str | None
    sender_address: str | None
    sent_at: datetime | None
    new_body_md: str = ""
    signature_md: str = ""
    quotes: tuple[AppQuote, ...] = ()
    thread_id: int | None = None
    parent_id: int | None = None
    copies: int = 0
    attachments: tuple[tuple[str, str | None], ...] = ()
    images: tuple[tuple[str, bool | None], ...] = ()
    source_thread_id: int | None = None
    derived_from_mail_id: int | None = None
    conversation_key: str | None = None  # Conversation Index의 대화 키(원본 속성, 앱 판정 아님)
    excluded: bool = False  # 분류에서 제외된 메일(설계상 첨부·그림을 분석하지 않는다)


def visible(text: str | None) -> str:
    """보이는 글자: Markdown 기호·링크 주소·그림 자리표시자를 빼고 공백을 하나로, NFC."""
    s = unicodedata.normalize("NFC", text or "")
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r" \(https?://[^\s()]+\)", "", s)
    s = re.sub(r"\[cid:[^\]]*\]|이미지", "", s)
    # '-'는 끝에 둔다. 앞에 두면 문자 범위가 되어 영문도 지워진다.
    return re.sub(r"[\s*_#>|`\\•·-]+", " ", s).strip()


def ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def message_key(message_id: str | None) -> str:
    return (message_id or "").strip().strip("<>").strip().lower()


def body_without_signature(mail: AppMail) -> str:
    """보이는 새 본문에서 끝의 서명을 뺀 글자. 앱은 서명을 새 본문에 둔 채 `signature_md`에 따로 적는다."""
    body, sig = visible(mail.new_body_md), visible(mail.signature_md)
    if sig and body.endswith(sig):
        return body[: -len(sig)].strip()
    return body


def markdown_tables(text: str | None) -> list[list[list[str]]]:
    """Markdown 표들을 행·열 칸 글자로 읽는다(구분 줄은 뺀다)."""
    tables: list[list[list[str]]] = []
    rows: list[list[str]] = []
    for line in [*(text or "").splitlines(), ""]:
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c) or not any(cells):
                rows.append(cells)
            continue
        if rows:
            tables.append(rows)
            rows = []
    return tables


def _cell_text(rows: Iterable[Iterable[str]]) -> str:
    return visible(" ".join(c for row in rows for c in row))


def gold_cells(table: Mapping[str, Any]) -> list[list[str]]:
    """정답 표의 칸. 병합 칸(`merged`)은 앱의 병합 칸 채우기처럼 병합된 모든 칸에 첫 칸 값을 넣는다."""
    cells = [list(row) for row in table.get("cells") or []]
    for span in table.get("merged") or []:
        top, left = int(span["row"]), int(span["col"])
        if top >= len(cells) or left >= len(cells[top]):
            continue
        value = cells[top][left]
        for r in range(top, min(top + int(span.get("rowspan") or 1), len(cells))):
            for c in range(left, min(left + int(span.get("colspan") or 1), len(cells[r]))):
                if (r, c) != (top, left) and not cells[r][c].strip():
                    cells[r][c] = value
    return cells


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _depth_bucket(depth: int) -> str:
    return "1" if depth <= 1 else "2-4" if depth <= 4 else "5+"


def _derived_group(
    case: Mapping[str, Any], by_message: Mapping[str, list[AppMail]]
) -> Mapping[str, Any] | None:
    """따로 채점할 파생 가지.

    빈 객체(`members` 없음)와 같은 대화 키의 전달(설계 결정 1)은 파생 가지가 아니다.
    """
    derived = case.get("derived")
    if not derived or not derived.get("members"):
        return None
    ids = {m["oid"]: m["message_id"] for m in case["messages"]}

    def key(oid: str | None) -> str | None:
        matches = by_message.get(message_key(ids.get(oid or "")), [])
        return matches[0].conversation_key if len(matches) == 1 else None

    parent_key, root_key = key(derived.get("parent")), key(derived.get("root"))
    if parent_key is not None and parent_key == root_key:
        return None
    return dict(derived)


def _source_thread(mail: AppMail) -> int | None:
    return mail.source_thread_id if mail.source_thread_id is not None else mail.thread_id


@dataclass
class Item:
    total: int = 0
    correct: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    judged: set[str] = field(default_factory=set)
    groups: dict[str, dict[str, Counter[str]]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def add(self, ok: bool, *, oid: str, mail_id: int | None, kind: str = "", **groups: str) -> None:
        self.total += 1
        self.correct += ok
        self.judged.add(oid)
        for name, value in groups.items():
            counts = self.groups.setdefault(name, {}).setdefault(value, Counter())
            counts["total"] += 1
            counts["correct"] += ok
        if not ok:
            self.failures.append({"oid": oid, "mail_id": mail_id, "kind": kind})

    def report(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "total": self.total,
            "correct": self.correct,
            "rate": round(self.correct / self.total, 4) if self.total else None,
            "failure_kinds": dict(Counter(f["kind"] for f in self.failures).most_common()),
        }
        for name, values in self.groups.items():
            out[f"by_{name}"] = {
                v: {"total": c["total"], "correct": c["correct"], "rate": round(c["correct"] / c["total"], 4)}
                for v, c in sorted(values.items())
            }
        out.update(self.extra)
        out["failures"] = self.failures
        out["judged"] = sorted(self.judged)  # 비교(--base)가 양쪽 모두 판정한 번호만 보게 한다.
        return out


class _Scorer:
    def __init__(self, gold: Mapping[str, Any], mails: Sequence[AppMail]) -> None:
        self.originals: dict[str, Mapping[str, Any]] = {o["oid"]: o for o in gold.get("originals", [])}
        self.gold = gold
        self.mails = {m.id: m for m in mails}
        self.headers: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for o in self.originals.values():
            for block in o.get("quote_blocks", []):
                self.headers[block["original"]].append(block.get("header") or {})
        self.match: dict[str, int] = {}
        self.restore = Item()
        self.missing: list[str] = []
        self.extra: list[int] = []
        self._match_pst()
        self._match_restored()

    def thread_merge_cases(self) -> Item:
        item = Item()
        by_key = {
            message_key(mail.message_id): mail
            for mail in self.mails.values()
            if mail.message_id and not mail.is_restored
        }
        for case in self.gold.get("thread_merge_cases", []):
            steps = case["steps"]
            if steps and steps[-1]["comparison_available"]:
                kind = self._merge_failure(case, steps[-1], by_key)
                item.add(not kind, oid=case["id"], mail_id=None, kind=kind)
        return item

    def _merge_failure(
        self, case: Mapping[str, Any], step: Mapping[str, Any], by_key: Mapping[str, AppMail]
    ) -> str:
        sends: dict[str, set[int]] = defaultdict(set)
        group_ids: list[set[int | None]] = []
        groups = case["threads"]
        keys = {group.get("conversation_guid") for group in groups}
        # 같은 대화 키의 전달은 설계 결정 1(2026-12-09)에 따라 원래 분류 1·관리 1로 읽는다. 옛 형식의 파생
        # 그룹(derived_from_message_id)이 있으면 그 시작 메일의 메일 단위 부모가 전달한 메일인지도 본다.
        # 옛 형식의 expected_threads(2)는 옛 해석이라 쓰지 않는다. 다시 만든 정답 형식도 같은 판정이다.
        derived = case["kind"] == "forward" and len(keys) == 1 and None not in keys
        source_groups: set[int | None] = set()
        for group in groups:
            group_ids.append(set())
            for member in group["members"]:
                mail = by_key.get(message_key(member["message_id"]))
                if mail is None:
                    return "missing_member"
                sends[member["oid"]].add(mail.id)
                group_ids[-1].add(mail.thread_id)
                source_groups.add(_source_thread(mail))
            if derived and (parent_key := message_key(group.get("derived_from_message_id"))):
                parent = by_key.get(parent_key)
                start = by_key.get(
                    message_key(group.get("root_message_id") or group["members"][0]["message_id"])
                )
                if parent is None or start is None or start.parent_id != parent.id:
                    return "missing_derivation"
        if any(len(ids) != 1 or None in ids for ids in group_ids):
            return "split"
        expected = 1 if derived else step["expected_threads"]
        managed = set().union(*group_ids)
        if len(managed) != expected:
            return "split" if len(managed) > expected else "merged"
        if derived and (None in source_groups or len(source_groups) != 1):
            return "missing_source_group"
        for reference in step["quote_targets"]:
            owner = by_key.get(message_key(reference["message_id"]))
            depth = reference["depth"]
            if owner is None or not 1 <= depth <= len(owner.quotes):
                return "missing_quote"
            target = owner.quotes[depth - 1].quoted_mail_id
            if target is None or target not in self.mails:
                return "unlinked_quote"
            sends[reference["send_id"]].add(target)
        for pair in case.get("message_pairs", []):
            endpoints = []
            for side in ("left", "right"):
                endpoint = pair[side]
                mail = by_key.get(message_key(endpoint["message_id"]))
                depth = endpoint.get("depth")
                if mail is None or (depth is not None and not 1 <= depth <= len(mail.quotes)):
                    return "missing_pair"
                target = mail.id if depth is None else mail.quotes[depth - 1].quoted_mail_id
                endpoints.append(target)
            if None in endpoints or (endpoints[0] == endpoints[1]) != (pair["identity"] == "same_send"):
                return "wrong_pair_identity"
        if any(len(ids) != 1 for ids in sends.values()):
            return "split_send"
        actual = set().union(*sends.values())
        if len(actual) != step["expected_sends"]:
            return "wrong_send_count"
        if {mail.id for mail in self.mails.values() if mail.thread_id in managed} != actual:
            return "wrong_member_count"
        return ""

    def complex_threads(self) -> Item:
        item = Item()
        by_message: dict[str, list[AppMail]] = defaultdict(list)
        source_members: dict[int | None, set[int]] = defaultdict(set)
        for mail in self.mails.values():
            if not mail.is_restored:
                if mail.message_id:
                    by_message[message_key(mail.message_id)].append(mail)
                source_members[_source_thread(mail)].add(mail.id)
        for case in self.gold.get("complex_threads", []):
            kind = self._complex_failure(case, by_message, source_members)
            structure = "derived" if _derived_group(case, by_message) else "main"
            item.add(not kind, oid=case["id"], mail_id=None, kind=kind, structure=structure)
        return item

    def _complex_failure(
        self,
        case: Mapping[str, Any],
        by_message: Mapping[str, list[AppMail]],
        source_members: Mapping[int | None, set[int]],
    ) -> str:
        by_oid: dict[str, AppMail] = {}
        for member in case["messages"]:
            matches = by_message.get(message_key(member["message_id"]), [])
            if len(matches) != 1:
                return "missing_member"
            by_oid[member["oid"]] = matches[0]

        groups: dict[str, Mapping[str, Any]] = {"main": case}
        final = dict(case["steps"][-1])
        main_oids = list(case["members"])
        ordered = [list(case["members"])]  # 보낸 시각 순서는 정답이 준 목록마다 확인한다
        if derived := _derived_group(case, by_message):
            groups["derived"] = derived
            ordered.append(list(derived["members"]))
        elif (old := case.get("derived")) and old.get("members"):
            # 옛 형식의 같은 대화 키 파생 가지(설계 결정 1): 원래 분류에서도 한 스레드로 읽는다
            main_oids += [oid for oid in old["members"] if oid not in main_oids]
            ordered.append(list(old["members"]))
            final["main"] = final.get("main", 0) + final.get("derived", 0)
            final["derived"] = 0
        expected_oids = [*main_oids, *(oid for oid in groups.get("derived", {}).get("members", []))]
        if any(oid not in by_oid for oid in expected_oids):
            return "missing_member"
        member_oids = {"main": main_oids, **({"derived": list(derived["members"])} if derived else {})}
        members = {name: [by_oid[oid] for oid in oids] for name, oids in member_oids.items()}
        origins = [{_source_thread(mail) for mail in mails} for mails in members.values()]
        if any(len(ids) != 1 or None in ids for ids in origins):
            return "split"
        if len(set().union(*origins)) != len(groups):
            return "merged"

        if (
            len(expected_oids) != len({mail.id for mail in by_oid.values()})
            or set(expected_oids) != by_oid.keys()
            or final.get("derived", 0) != len(members.get("derived", []))
        ):
            return "wrong_member_count"
        for name, mails in members.items():
            ids = {mail.id for mail in mails}
            if len(mails) != final[name] or ids != source_members[_source_thread(mails[0])]:
                return "wrong_member_count"
        # 정답의 부모 없는 구성원은 여럿일 수 있다(대화를 다시 연 메일). 그룹 밖을 부모로 둔 메일 집합이
        # 정답의 부모 없는 구성원 집합과 같고 정답 root가 그 안에 있어야 한다. 파생 가지의 시작은 root 하나다.
        parentless = {m["oid"] for m in case["messages"] if not message_key(m.get("parent_message_id"))}
        for name, mails in members.items():
            ids = {mail.id for mail in mails}
            root = by_oid.get(groups[name]["root"])
            heads = (
                {by_oid[oid].id for oid in member_oids[name] if oid in parentless}
                if name == "main"
                else {root.id}
                if root
                else set()
            )
            if (
                root is None
                or root.id not in heads
                or {m.id for m in mails if m.parent_id not in ids} != heads
            ):
                return "wrong_root"

        if any(mail.derived_from_mail_id is not None for mail in members["main"]):
            return "missing_derivation"
        if derived:
            parent = by_oid.get(derived["parent"])
            if (
                parent is None
                or parent not in members["main"]
                or any(mail.derived_from_mail_id != parent.id for mail in members["derived"])
            ):
                return "missing_derivation"
            if by_oid[derived["root"]].parent_id != parent.id:
                return "missing_derivation"
        for member in case["messages"]:
            mail = by_oid[member["oid"]]
            expected = message_key(member["parent_message_id"])
            if mail.parent_id is None:
                if expected:
                    return "wrong_parent"
            else:
                actual_parent = self.mails.get(mail.parent_id)
                if not expected or actual_parent is None or message_key(actual_parent.message_id) != expected:
                    return "wrong_parent"
        for oids in ordered:
            if any(a is None or b is None or a > b for a, b in pairwise(by_oid[o].sent_at for o in oids)):
                return "wrong_order"
        return ""

    # --- 짝짓기 -------------------------------------------------------------
    def recoverable(self, oid: str) -> bool:
        return any(
            (h.get("from_text") or "").strip() and (h.get("sent_text") or "").strip()
            for h in self.headers[oid]
        )

    def _match_pst(self) -> None:
        by_key = {message_key(m.message_id): m.id for m in self.mails.values() if not m.is_restored}
        seen: set[int] = set()
        for oid, o in self.originals.items():
            if not o.get("in_pst"):
                continue
            mid = by_key.get(message_key(o.get("message_id")))
            if mid is None:
                self.missing.append(oid)
            else:
                self.match[oid] = mid
                seen.add(mid)
        self.extra = sorted(mid for key, mid in by_key.items() if mid not in seen)

    def _gold_subjects(self, o: Mapping[str, Any]) -> set[str]:
        """정답 원래 메일의 제목과 그 메일을 인용한 머리의 제목(비교용). 모두 없으면 빈 집합."""
        subjects = {normalize_subject(o.get("subject"))}
        subjects |= {normalize_subject(h.get("subject_text")) for h in self.headers[o["oid"]]}
        subjects.discard("")
        return subjects

    def _conditions(self, o: Mapping[str, Any], m: AppMail) -> tuple[float, set[str]]:
        """복원 후보 조건 중 어긋난 것(sender·time·subject)과 새 본문 유사도."""
        failed: set[str] = set()
        sender = o.get("from") or {}
        names = {
            (sender.get("name") or "").strip().casefold(),
            (sender.get("address") or "").strip().casefold(),
        }
        names.discard("")
        mine = {(m.sender_name or "").strip().casefold(), (m.sender_address or "").strip().casefold()}
        mine.discard("")
        if not names & mine:
            failed.add("sender")
        want, got = parse_time(o.get("sent_at")), m.sent_at
        if want is None or got is None or abs((want - got).total_seconds()) > RESTORE_SECONDS:
            failed.add("time")
        # 머리에 제목이 없는 인용이면 앱은 부모 제목을 쓴다. 그때는 제목을 조건으로 보지 않는다.
        subjects = self._gold_subjects(o)
        if subjects and normalize_subject(m.subject) not in subjects:
            failed.add("subject")
        body = o.get("body") or {}
        new_text = visible(body.get("new_text"))
        with_sig = visible(f"{body.get('new_text') or ''} {(body.get('signature') or {}).get('text') or ''}")
        # 서명을 떼었는지는 서명 항목이 따로 잰다. 짝짓기는 뗀 쪽·안 뗀 쪽 중 가까운 것으로 본다.
        score = max(
            similarity(new_text, body_without_signature(m)), similarity(with_sig, visible(m.new_body_md))
        )
        return score, failed

    def _candidate(self, o: Mapping[str, Any], m: AppMail) -> float | None:
        score, failed = self._conditions(o, m)
        return score if not failed and score >= RESTORE_MIN else None

    def _near_miss(self, o: Mapping[str, Any], restored: Sequence[AppMail]) -> str:
        """복원 짝이 없을 때, 보낸 사람·본문은 맞는데 시각이나 제목만 어긋난 복원된 메일이 있는지."""
        kinds = set()
        for m in restored:
            score, failed = self._conditions(o, m)
            if score >= RESTORE_MIN and len(failed) == 1 and "sender" not in failed:
                kinds |= failed
        return "wrong_time" if "time" in kinds else "wrong_subject" if "subject" in kinds else "not_restored"

    def _match_restored(self) -> None:
        quoted_only = [o for o in self.originals.values() if not o.get("in_pst")]
        restored = [m for m in self.mails.values() if m.is_restored]
        candidates: dict[int, list[tuple[float, str]]] = defaultdict(list)
        for m in restored:
            for o in quoted_only:
                score = self._candidate(o, m)
                if score is not None:
                    candidates[m.id].append((score, o["oid"]))
        attached: dict[str, list[tuple[float, int]]] = defaultdict(list)
        for mid, scored in candidates.items():
            score, oid = max(scored)
            attached[oid].append((score, mid))
        item = self.restore
        for m in restored:
            if m.id not in candidates:
                item.extra.setdefault("extra_restored", []).append(m.id)
        for oid, pairs in attached.items():
            if not self.recoverable(oid):
                item.extra.setdefault("should_not_restore", []).extend(mid for _, mid in pairs)
            self.match[oid] = max(pairs)[1]
        splits = merged = 0
        for o in quoted_only:
            oid = o["oid"]
            if not self.recoverable(oid):
                continue
            pairs = attached.get(oid, [])
            if pairs:
                ok = len(pairs) == 1
                splits += len(pairs) - 1
                item.add(ok, oid=oid, mail_id=self.match[oid], kind="" if ok else "split")
            elif any(oid in {c for _, c in scored} for scored in candidates.values()):
                merged += 1
                item.add(False, oid=oid, mail_id=None, kind="merged")
            else:
                item.add(False, oid=oid, mail_id=None, kind=self._near_miss(o, restored))
        item.extra["split_extra"] = splits
        item.extra["merged"] = merged
        item.extra["extra_restored_count"] = len(item.extra.get("extra_restored", []))
        item.extra["should_not_restore_count"] = len(item.extra.get("should_not_restore", []))

    # --- 항목 ---------------------------------------------------------------
    def signature(self) -> Item:
        item = Item()
        for oid, mid in self.match.items():
            sig = (self.originals[oid].get("body") or {}).get("signature") or {}
            fmt = sig.get("format") or "none"
            want = visible(sig.get("text")) if fmt != "none" else ""
            got = visible(self.mails[mid].signature_md)
            source = "pst" if self.originals[oid].get("in_pst") else "restored"
            if not want:
                item.add(not got, oid=oid, mail_id=mid, kind="spurious", format="none", source=source)
            elif not got:
                item.add(False, oid=oid, mail_id=mid, kind="missed", format=fmt, source=source)
            else:
                ok = ratio(want, got) >= SIGNATURE_MIN
                kind = "" if ok else "under" if len(got) < len(want) else "over"
                item.add(ok, oid=oid, mail_id=mid, kind=kind, format=fmt, source=source)
        return item

    def new_body(self) -> Item:
        item = Item()
        scores: list[float] = []
        for oid, mid in self.match.items():
            body = self.originals[oid].get("body") or {}
            # 정답 new_text에는 끼워 넣은 답이 이미 들어 있다(inline_replies는 그 부분의 목록).
            score = ratio(visible(body.get("new_text")), body_without_signature(self.mails[mid]))
            scores.append(score)
            source = "pst" if self.originals[oid].get("in_pst") else "restored"
            kind = ""
            if score < NEW_BODY_MIN:
                # 서명을 붙이면 맞는 경우는 서명을 못 뗀 것이다(서명 항목의 실패가 여기에도 번진 것).
                with_sig = f"{body.get('new_text') or ''} {(body.get('signature') or {}).get('text') or ''}"
                full = ratio(visible(with_sig), visible(self.mails[mid].new_body_md))
                kind = "signature_left" if full >= NEW_BODY_MIN else "text"
            item.add(score >= NEW_BODY_MIN, oid=oid, mail_id=mid, kind=kind, source=source)
        item.extra["mean_similarity"] = round(sum(scores) / len(scores), 4) if scores else None
        return item

    def _target(self, original: str) -> tuple[int | None, bool]:
        """인용 단계가 이어져야 할 앱 메일과, 이어져야 하는지."""
        o = self.originals.get(original) or {}
        if o.get("in_pst") or self.recoverable(original):
            return self.match.get(original), True
        return None, False

    def quote_link(self) -> Item:
        item = Item()
        for oid, o in self.originals.items():
            mid = self.match.get(oid)
            if not o.get("in_pst") or mid is None:
                continue
            quotes = self.mails[mid].quotes
            for block in o.get("quote_blocks", []):
                depth = int(block.get("depth") or 1)
                original = block["original"]
                target, linkable = self._target(original)
                groups = {
                    "depth": _depth_bucket(depth),
                    "style": (block.get("header") or {}).get("style") or "unknown",
                    "in_mailbox": "yes" if (self.originals.get(original) or {}).get("in_pst") else "no",
                }
                if depth > len(quotes):
                    item.add(False, oid=oid, mail_id=mid, kind="no_block", **groups)
                    continue
                got = quotes[depth - 1].quoted_mail_id
                if not linkable:
                    item.add(got is None, oid=oid, mail_id=mid, kind="wrong_link", **groups)
                elif target is not None and got == target:
                    item.add(True, oid=oid, mail_id=mid, **groups)
                else:
                    # 원래 메일의 복원 짝이 없으면(복원 항목 실패) 이어진 곳을 판정할 수 없다.
                    kind = (
                        "target_unmatched"
                        if target is None
                        else "empty_link"
                        if got is None
                        else "other_mail"
                    )
                    item.add(False, oid=oid, mail_id=mid, kind=kind, **groups)
        return item

    def subject(self) -> Item:
        item = Item()
        for oid, mid in self.match.items():
            o = self.originals[oid]
            got = self.mails[mid].subject or ""
            if o.get("in_pst"):
                wants = {o.get("subject") or ""}
                source = "pst"
            else:
                wants = {(o.get("subject") or "").strip()}
                wants |= {(h.get("subject_text") or "").strip() for h in self.headers[oid]}
                wants.discard("")
                if not wants:
                    continue  # 인용 머리에 제목이 없으면 앱이 부모 제목을 쓰므로 재지 않는다.
                got = got.strip()
                source = "restored"
            ok = got in wants
            item.add(ok, oid=oid, mail_id=mid, kind="broken" if "�" in got else "different", source=source)
        return item

    def thread(self) -> Item:
        item = Item()
        app_thread = {mid: self.mails[mid].thread_id for mid in self.match.values()}
        gold_of: dict[int, str] = {}
        members: dict[str, list[str]] = {}
        owner = {
            oid: thread["thread"] for thread in self.gold.get("threads", []) for oid in thread["members"]
        }
        managed: dict[str, str] = {}
        for case in self.gold.get("thread_merge_cases", []):
            if case["expected_thread_action"] == "merge":
                group = case["id"]
                for thread in case["threads"]:
                    for member in thread["members"]:
                        if original := owner.get(member["oid"]):
                            managed[original] = group
        for t in self.gold.get("threads", []):
            kept = [oid for oid in t.get("members", []) if self._counted(oid)]
            group = managed.get(t["thread"], t["thread"])
            members.setdefault(group, []).extend(kept)
            for oid in kept:
                if oid in self.match:
                    gold_of[self.match[oid]] = group
        app_members: dict[int | None, list[int]] = defaultdict(list)
        for m in self.mails.values():
            app_members[m.thread_id].append(m.id)
        count_ok = changed_total = changed_ok = 0
        scored = [t for t in self.gold.get("threads", []) if members[managed.get(t["thread"], t["thread"])]]
        for t in scored:
            group = managed.get(t["thread"], t["thread"])
            kept = members[group]
            mids = [self.match[oid] for oid in kept if oid in self.match]
            threads = {app_thread[mid] for mid in mids}
            if len(mids) < len(kept):
                ok, kind = False, "missing_member"
            elif len(threads) != 1 or None in threads:
                ok, kind = False, "split"
            else:
                (tid,) = threads
                others = {gold_of.get(mid) for mid in app_members[tid]} - {group, None}
                ok, kind = not others, "mixed"
            same_count = len(threads) == 1 and len(app_members[min(threads, key=str)]) == len(kept)
            count_ok += same_count
            if t.get("subject_changed"):
                changed_total += 1
                changed_ok += ok
            item.add(ok, oid=t["thread"], mail_id=None, kind=kind)
        pairs_gold = pairs_app = pairs_both = 0
        matched = sorted(gold_of)
        for i, a in enumerate(matched):
            for b in matched[i + 1 :]:
                same_gold = gold_of[a] == gold_of[b]
                same_app = app_thread[a] is not None and app_thread[a] == app_thread[b]
                pairs_gold += same_gold
                pairs_app += same_app
                pairs_both += same_gold and same_app
        parents_ok = parents_total = 0
        for oid, mid in self.match.items():
            parent = self.originals[oid].get("parent")
            if parent is not None and not self._counted(parent):
                continue
            want = self.match.get(parent) if parent else None
            if parent and want is None:
                continue
            parents_total += 1
            parents_ok += self.mails[mid].parent_id == want
        total = len(scored)
        item.extra.update(
            count_match_rate=round(count_ok / total, 4) if total else None,
            pair_precision=round(pairs_both / pairs_app, 4) if pairs_app else None,
            pair_recall=round(pairs_both / pairs_gold, 4) if pairs_gold else None,
            parent_rate=round(parents_ok / parents_total, 4) if parents_total else None,
            subject_changed_rate=round(changed_ok / changed_total, 4) if changed_total else None,
        )
        return item

    def _counted(self, oid: str) -> bool:
        o = self.originals.get(oid) or {}
        return bool(o.get("in_pst")) or self.recoverable(oid)

    def duplicate(self) -> Item:
        item = Item()
        for d in self.gold.get("duplicates", []):
            mid = self.match.get(d["oid"])
            got = self.mails[mid].copies if mid is not None else 0
            ok = mid is not None and got == int(d.get("copies") or 0)
            item.add(
                ok,
                oid=d["oid"],
                mail_id=mid,
                kind="copies" if mid else "missing",
                reason=d.get("reason") or "",
            )
        for r in self.gold.get("resends", []):
            mids = [self.match.get(oid) for oid in r.get("oids", [])]
            ok = None not in mids and len(set(mids)) == len(mids)
            item.add(ok, oid="+".join(r.get("oids", [])), mail_id=None, kind="merged", reason="resend")
        return item

    def attachment(self) -> Item:
        item = Item()
        files_total = files_found = 0
        for oid, mid in self.match.items():
            o = self.originals[oid]
            if not o.get("in_pst"):
                continue
            want = Counter((a["filename"], a.get("sha256")) for a in o.get("attachments", []))
            got = Counter(self.mails[mid].attachments)
            files_total += sum(want.values())
            files_found += sum((want & got).values())
            if want == got:
                item.add(True, oid=oid, mail_id=mid)
                continue
            names_want = Counter(n for n, _ in want.elements())
            names_got = Counter(n for n, _ in got.elements())
            kind = "missing" if names_want - names_got else "extra" if names_got - names_want else "hash"
            item.add(False, oid=oid, mail_id=mid, kind=kind)
        item.extra["file_recall"] = round(files_found / files_total, 4) if files_total else None
        return item

    def image(self) -> Item:
        item = Item()
        present = role_ok = content_as_decorative = excluded = 0
        for oid, mid in self.match.items():
            o = self.originals[oid]
            mail = self.mails[mid]
            if mail.excluded:
                # 제외된 메일은 설계상 그림을 분석하지 않는다. 역할 판정 실패로 세지 않고 따로 센다.
                excluded += sum(1 for img in o.get("images", []) if not img.get("external"))
                continue
            for img in o.get("images", []):
                if img.get("external"):
                    continue
                pool = dict(mail.images)
                if img.get("section") == "quote":
                    depth = int(img.get("depth") or 1)
                    if 0 < depth <= len(mail.quotes):
                        linked = mail.quotes[depth - 1].quoted_mail_id
                        if linked in self.mails:
                            pool.update(self.mails[linked].images)
                sha = img.get("sha256") or ""
                role = img.get("role") or ""
                if sha not in pool:
                    item.add(False, oid=oid, mail_id=mid, kind="missing", role=role)
                    continue
                present += 1
                decorative = pool[sha]
                expect = role in DECORATIVE_ROLES
                ok = decorative is not None and decorative == expect
                role_ok += ok
                if not expect and decorative:
                    content_as_decorative += 1
                kind = (
                    "unjudged"
                    if decorative is None
                    else "content_as_decorative"
                    if not expect
                    else "decorative_as_content"
                )
                item.add(ok, oid=oid, mail_id=mid, kind=kind, role=role)
        item.extra.update(
            recall=round(present / item.total, 4) if item.total else None,
            role_rate=round(role_ok / present, 4) if present else None,
            content_as_decorative=content_as_decorative,
            excluded_mail_images=excluded,
        )
        return item

    def table(self) -> Item:
        item = Item()
        cells_total = cells_ok = 0
        for oid, mid in self.match.items():
            o = self.originals[oid]
            mail = self.mails[mid]
            wanted: dict[tuple[str, int], list[Mapping[str, Any]]] = defaultdict(list)
            for t in o.get("tables", []):
                if t.get("role") != "layout":
                    wanted[(t.get("section") or "new", int(t.get("depth") or 0))].append(t)
            for (section, depth), tables in sorted(wanted.items()):
                if section == "new":
                    got = markdown_tables(mail.new_body_md)
                elif 0 < depth <= len(mail.quotes):
                    got = markdown_tables(mail.quotes[depth - 1].text_md)
                else:
                    got = []
                item.add(len(got) == len(tables), oid=oid, mail_id=mid, kind="count", section=section)
                for want, have in zip(tables, got, strict=False):
                    cells_total += 1
                    cells_ok += ratio(_cell_text(gold_cells(want)), _cell_text(have)) >= TABLE_MIN
        item.extra["cell_pass_rate"] = round(cells_ok / cells_total, 4) if cells_total else None
        return item


def evaluate(gold: Mapping[str, Any], mails: Sequence[AppMail]) -> dict[str, Any]:
    """정답과 앱 메일들로 항목별 결과를 만든다."""
    scorer = _Scorer(gold, mails)
    items = {
        "signature": scorer.signature(),
        "new_body": scorer.new_body(),
        "quote_link": scorer.quote_link(),
        "restore": scorer.restore,
        "subject": scorer.subject(),
        "thread": scorer.thread(),
        "duplicate": scorer.duplicate(),
        "attachment": scorer.attachment(),
        "image": scorer.image(),
        "table": scorer.table(),
    }
    if "thread_merge_cases" in gold:
        items["thread_merge_cases"] = scorer.thread_merge_cases()
    if "complex_threads" in gold:
        items["complex_threads"] = scorer.complex_threads()
    if "parser_cases" in gold:
        # 파서 사례 채점은 이 모듈의 자료형을 쓰므로 순환 import를 피해 여기서 읽는다.
        from mailmgr.features.ingestion.domain.gold_parser_eval import score_parser_cases

        items["parser_cases"] = score_parser_cases(gold, mails)
    return {
        "gold_schema": gold.get("schema_version"),
        "items": {name: item.report() for name, item in items.items()},
        "unmatched": {"missing_mails": scorer.missing, "extra_mails": scorer.extra},
        "unscored_sections": sorted(set(gold) - GOLD_SECTIONS),
    }


def _failure_ids(item: Mapping[str, Any]) -> set[str]:
    return {f"{f['oid']}" for f in item.get("failures", [])}


def compare(base: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """두 보고서의 항목별 비율 변화와 맞음↔틀림이 바뀐 정답 번호.

    한쪽에서만 판정된 번호(짝을 잃거나 새로 얻은 메일)는 `only_one_side`로 따로 센다.
    """
    out: dict[str, Any] = {}
    names = (*ITEMS, "thread_merge_cases", "parser_cases", "complex_threads")
    for name in names:
        if name not in base.get("items", {}) and name not in new.get("items", {}) and name not in ITEMS:
            continue
        b = base.get("items", {}).get(name) or {}
        n = new.get("items", {}).get(name) or {}
        bf, nf = _failure_ids(b), _failure_ids(n)
        both = set(b.get("judged", [])) & set(n.get("judged", []))
        either = set(b.get("judged", [])) ^ set(n.get("judged", []))
        out[name] = {
            "base": b.get("rate"),
            "new": n.get("rate"),
            "fixed": sorted((bf - nf) & both),
            "broken": sorted((nf - bf) & both),
            "only_one_side": sorted(either),
        }
    return out
