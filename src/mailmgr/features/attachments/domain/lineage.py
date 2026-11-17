"""파일 이름·스레드·규칙 추출 낱말로 문서 판을 잇는 순수 규칙."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import combinations

JACCARD = 0.5
_SEPARATORS = re.compile(r"[_\-.\s]+")
_WORD = re.compile(r"(?:^| )(?P<label>최종|final|수정본|수정|초안|draft)$")
_NUMBER = re.compile(
    r"(?:^| )(?P<label>(?:ver|v)\d+(?: \d+)*|rev ?(?:[a-z]|\d+)|개정\d+)$"
    r"|(?P<copy>\(\d+\))$"
)
_GROUPS = {
    "doc": "doc",
    "docx": "doc",
    "xls": "xls",
    "xlsx": "xls",
    "xlsm": "xls",
    "ppt": "ppt",
    "pptx": "ppt",
}


@dataclass(frozen=True)
class NameParts:
    stem: str
    label: str
    ext_group: str


def split_name(filename: str) -> NameParts:
    name = unicodedata.normalize("NFC", filename).strip().lower()
    base, dot, ext = name.rpartition(".")
    if not dot:
        base, ext = name, ""
    stem = _SEPARATORS.sub(" ", base).strip()
    labels: list[str] = []
    numbered = False
    while stem:
        match = _WORD.search(stem)
        if match is None and not numbered:
            match = _NUMBER.search(stem)
            if match is not None:
                numbered = True
        if match is None:
            break
        labels.append(match.group("label") or match.group("copy"))
        stem = stem[: match.start()].rstrip()
    return NameParts(stem, " ".join(reversed(labels)), _GROUPS.get(ext, ext))


@dataclass(frozen=True)
class FileFact:
    blob_hash: str
    stem: str
    label: str
    ext_group: str
    threads: frozenset[int]
    first_mail_id: int
    first_sent_at: str
    first_sender: str
    words: frozenset[str] | None


@dataclass(frozen=True)
class Version:
    blob_hash: str
    label: str
    ordinal: int
    first_mail_id: int
    first_sent_at: str
    is_latest: bool


@dataclass(frozen=True)
class Family:
    stem: str
    ext_group: str
    versions: tuple[Version, ...]


def _first(file: FileFact) -> tuple[str, int, str]:
    return file.first_sent_at, file.first_mail_id, file.blob_hash


def _marker(label: str) -> tuple[str, tuple[int, ...]] | None:
    # 낱말 표시는 최신판 판단에 관여하지 않는다. 번호가 함께 있으면 그 번호만 쓴다.
    label = re.sub(r"(?:^| )(?:최종|final|수정본|수정|초안|draft)(?= |$)", "", label).strip()
    if match := re.fullmatch(r"(ver|v)(\d+(?: \d+)*)", label):
        return "v", tuple(int(n) for n in match[2].split())
    if match := re.fullmatch(r"rev ?([a-z])", label):
        return "rev_letter", (ord(match[1]),)
    if match := re.fullmatch(r"rev ?(\d+)", label):
        return "rev_number", (int(match[1]),)
    if match := re.fullmatch(r"개정(\d+)", label):
        return "개정", (int(match[1]),)
    if match := re.fullmatch(r"\((\d+)\)", label):
        return "copy", (int(match[1]),)
    return None


def _versions(files: list[FileFact]) -> tuple[Version, ...]:
    markers = {f.blob_hash: _marker(f.label) for f in files}
    kinds = {m[0] if m else None for m in markers.values()}
    if len(kinds) == 1 and None not in kinds:
        ordered = sorted(files, key=lambda f: (markers[f.blob_hash], _first(f)))
    else:
        ordered = sorted(files, key=_first)
    return tuple(
        Version(f.blob_hash, f.label, i, f.first_mail_id, f.first_sent_at, i == len(ordered))
        for i, f in enumerate(ordered, 1)
    )


def _components(files: list[FileFact]) -> list[list[FileFact]]:
    parents = list(range(len(files)))

    def root(i: int) -> int:
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    def link(a: int, b: int) -> None:
        parents[root(a)] = root(b)

    by_thread: dict[int, int] = {}
    by_sender: dict[str, list[int]] = defaultdict(list)
    for i, f in enumerate(files):
        for thread in sorted(f.threads):
            link(i, by_thread.setdefault(thread, i))
        if f.first_sender:
            by_sender[f.first_sender].append(i)
    for indices in by_sender.values():
        marked = next((i for i in indices if files[i].label), None)
        if marked is not None:
            for i in indices:
                link(i, marked)
    # 이름과 확장자가 같은 후보 안에서도 연결이 끝난 덩어리는 낱말 비교를 생략한다.
    if len({root(i) for i in range(len(files))}) > 1:
        textual = [i for i, f in enumerate(files) if f.words]
        for a, b in combinations(textual, 2):
            if root(a) == root(b):
                continue
            left, right = files[a].words, files[b].words
            if left and right and len(left & right) / len(left | right) >= JACCARD:
                link(a, b)
    groups: dict[int, list[FileFact]] = defaultdict(list)
    for i, f in enumerate(files):
        groups[root(i)].append(f)
    return list(groups.values())


def families(files: Sequence[FileFact]) -> list[Family]:
    unique: dict[str, FileFact] = {}
    for file in files:
        if not file.stem:
            continue
        previous = unique.get(file.blob_hash)
        if previous is None:
            unique[file.blob_hash] = file
        else:
            first = min((file, previous), key=_first)
            unique[file.blob_hash] = replace(first, threads=file.threads | previous.threads)
    candidates: dict[tuple[str, str], list[FileFact]] = defaultdict(list)
    for file in unique.values():
        candidates[file.stem, file.ext_group].append(file)
    result = []
    for (stem, ext), group in sorted(candidates.items()):
        if len(group) < 2:
            continue
        for component in _components(sorted(group, key=lambda f: f.blob_hash)):
            if len(component) > 1:
                result.append(Family(stem, ext, _versions(component)))
    return result
