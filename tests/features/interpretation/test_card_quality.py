"""저장 카드 측정. 모델 호출 없음. 결과 JSON의 모든 잎은 숫자다.

결과 JSON의 excluded는 입력 밖 정답 수다(decision, change, action, roles).
excluded_location은 입력 안에서 이미지·첨부에만 근거가 있는 정답 수다(decision, change, action).
detail은 저장된 완료 카드의 빈 상세 수(empty), 평균 글자 수(average_chars),
상세 생성 실패 수(failed)와 실행 기록의 자름 횟수(clipped)다.
상세가 빈 규칙·옛 카드도 평균에 포함한다. 상세 호출 수와 시간은 seconds.thread_card_detail에 있다.

MAILMGR_CARD_EVAL: mail.db가 있는 데이터 폴더(없으면 측정 건너뜀).
MAILMGR_CARD_EVAL_SAMPLE: 배포본 폴더(기본 pst_sample/2026-11-08_v1.0.0).
MAILMGR_CARD_EVAL_GOLD: 배포본 폴더 안의 정답 파일 이름(기본 thread_cards_gold_v1.json).
MAILMGR_CARD_EVAL_QA: 문항 JSON 경로. 여러 파일은 JSON 문자열 배열로 준다.
MAILMGR_CARD_EVAL_ADJUST: card_scoring 모듈에 정의한 눈 보정 JSON 경로.
MAILMGR_CARD_EVAL_RESULT: 숫자 보고서 경로(기본 데이터 폴더/card_eval_result.json).
"""

import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from .card_scoring import evaluate_cards, load_gold, load_questions, sample_mapping

DEFAULT_GOLD = "thread_cards_gold_v1.json"


def _sample() -> Path:
    return Path(os.environ.get("MAILMGR_CARD_EVAL_SAMPLE", "pst_sample/2026-11-08_v1.0.0"))


def _numeric(value):
    return (
        all(_numeric(v) for v in value.values()) if isinstance(value, dict) else type(value) in (int, float)
    )


def _measure(data: Path, sample: Path):
    gold_name = os.environ.get("MAILMGR_CARD_EVAL_GOLD", DEFAULT_GOLD)
    if Path(gold_name).name != gold_name:
        raise ValueError
    gold_path = sample / gold_name
    gold = load_gold(gold_path)
    raw = os.environ.get("MAILMGR_CARD_EVAL_QA")
    paths = (
        [Path(p) for p in json.loads(raw)]
        if raw and raw.lstrip().startswith("[")
        else [Path(raw)]
        if raw
        else [sample / "subset_no_image.json", sample / "ext_qa_v1.json"]
    )
    adjust = os.environ.get("MAILMGR_CARD_EVAL_ADJUST")
    adjustments = json.loads(Path(adjust).read_text(encoding="utf-8-sig")) if adjust else None
    db = (data / "mail.db").resolve()
    out = Path(os.environ.get("MAILMGR_CARD_EVAL_RESULT", str(data / "card_eval_result.json"))).resolve()
    # 평가 대상이나 입력 자료를 보고서로 덮어쓰지 않는다.
    inputs = [db, sample / "messages.jsonl", gold_path, *paths]
    if adjust:
        inputs.append(Path(adjust))
    if any(out == p.resolve() or (out.exists() and p.exists() and out.samefile(p)) for p in inputs):
        raise ValueError
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")  # 스레드 구성원·카드·실행 시간을 같은 읽기 스냅샷에서 가져온다.
        mapping, threads = sample_mapping(sample / "messages.jsonl", conn)
        questions = load_questions(paths, conn)
        result = evaluate_cards(conn, gold, mapping, threads, questions, adjustments)
    if not _numeric(result):
        raise ValueError
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    return result


def test_card_quality():
    data = os.environ.get("MAILMGR_CARD_EVAL")
    if not data or not _sample().is_dir():
        pytest.skip("0")
    try:
        result = _measure(Path(data), _sample())
    except Exception:
        # pytest의 긴 traceback이나 assertion introspection에 원문·경로가 섞이지 않게 한다.
        result = None
    if result is None:
        pytest.fail("error=1", pytrace=False)
    print("MAILMGR_CARD_EVAL_RESULT=" + json.dumps(result, ensure_ascii=True))


def _gold_files_well_formed(sample: Path) -> bool:
    gold = load_gold(sample / DEFAULT_GOLD)
    if len(gold.cards) != 30 or len(gold.states) != 93:
        raise ValueError
    messages = [
        json.loads(line)
        for line in (sample / "messages.jsonl").read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]
    ids = {m["id"] for m in messages}
    threads = {m["thread_id"] for m in messages}
    if not gold.states.keys() <= threads:
        raise ValueError
    membership = {m["id"]: m["thread_id"] for m in messages}
    v2_path = sample / "thread_cards_gold_v2.json"
    cards = gold.cards + load_gold(v2_path).cards if v2_path.exists() else gold.cards
    if any(membership.get(mid) != card["thread"] for card in cards for mid in card["roles"]):
        raise ValueError
    questions = json.loads((sample / "ext_qa_v1.json").read_text(encoding="utf-8-sig"))
    if Counter(q["type"] for q in questions) != {"reply_context": 10, "thread_state": 10}:
        raise ValueError
    if any(e["message_id"] not in ids for q in questions for e in q["evidence"]):
        raise ValueError
    lineage_path = sample / "lineage_gold_v1.json"
    if not lineage_path.exists():
        return False
    lineage = json.loads(lineage_path.read_text(encoding="utf-8-sig"))
    if lineage["version"] != 1 or not isinstance(lineage["families"], list):
        raise ValueError

    def hashes(value):
        if isinstance(value, str):
            return {value.casefold()} if re.fullmatch(r"[a-fA-F0-9]{64}", value) else set()
        if isinstance(value, dict):
            return set().union(*(hashes(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(hashes(v) for v in value))
        return set()

    documents = set().union(*(hashes(m.get("attachments", [])) for m in messages))
    if not documents:
        return False  # 배포본의 첨부 키 구조를 확인할 자료가 없으면 계보 검사는 건너뛴다.
    for family in lineage["families"]:
        versions = family["versions"]
        if not versions or not all(
            isinstance(v, str) and re.fullmatch(r"[a-fA-F0-9]{64}", v) for v in versions
        ):
            raise ValueError
        if not {v.casefold() for v in versions} <= documents:
            raise ValueError
    return (sample / "subset_no_image.json").exists()


def test_gold_files_well_formed():
    if not _sample().is_dir():
        pytest.skip("0")
    valid = False
    try:
        checked = _gold_files_well_formed(_sample())
        valid = True
    except Exception:
        checked = False
    if not valid:
        pytest.fail("error=1", pytrace=False)
    if not checked:
        pytest.skip("0")
