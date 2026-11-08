"""PoC-5: Python 3.12 SQLite에서 sqlite-vec 로드, Kiwi 토큰 FTS5 색인, 한 트랜잭션 쓰기를 확인한다.

실행: .venv\\Scripts\\python.exe poc\\poc5_sqlite.py <PST 경로> <작업 폴더>

샘플 메일 본문을 Kiwi로 토큰화해 FTS5에 넣고, 벡터는 무작위 1024차원으로 대신한다
(실제 임베딩 품질은 PoC-4·평가 세트에서 본다). 화면에는 측정값만 출력한다.
"""

from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import sys
import time

import numpy as np
import sqlite_vec
from kiwipiepy import Kiwi

sys.path.insert(0, os.path.dirname(__file__))
from poc4_kure import mail_texts  # noqa: E402

DIM = 1024
# 색인에 남길 품사: 명사류, 동사·형용사 어간, 어근, 외국어·숫자·한자
KEEP = re.compile(r"^(NN|NR|NP|VV|VA|XR|SL|SN|SH)")


def tokenize(kiwi: Kiwi, text: str) -> str:
    return " ".join(t.form for t in kiwi.tokenize(text) if KEEP.match(t.tag))


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, isolation_level=None)  # 트랜잭션을 직접 연다
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        f"""
        CREATE TABLE mail(id INTEGER PRIMARY KEY, folder TEXT, body TEXT);
        CREATE VIRTUAL TABLE mail_fts USING fts5(tokens, tokenize='unicode61');
        CREATE VIRTUAL TABLE mail_fts_raw USING fts5(body, tokenize='unicode61');
        CREATE VIRTUAL TABLE mail_vec USING vec0(
            mail_id INTEGER PRIMARY KEY, embedding float[{DIM}] distance_metric=cosine, folder TEXT
        );
        CREATE TABLE checkpoint(job TEXT PRIMARY KEY, position INTEGER);
        """
    )
    return con


def vec(rng: np.random.Generator) -> bytes:
    v = rng.standard_normal(DIM).astype(np.float32)
    return (v / np.linalg.norm(v)).tobytes()


def write_batch(con, rows, fail_after: int | None = None) -> None:
    """메일·FTS·벡터·진행 위치를 한 트랜잭션으로 쓴다. fail_after면 중간에 실패시킨다."""
    con.execute("BEGIN")
    try:
        for i, (mid, folder, body, tokens, emb) in enumerate(rows):
            if fail_after is not None and i == fail_after:
                raise RuntimeError("의도한 실패")
            con.execute("INSERT INTO mail VALUES (?,?,?)", (mid, folder, body))
            con.execute("INSERT INTO mail_fts(rowid, tokens) VALUES (?,?)", (mid, tokens))
            con.execute("INSERT INTO mail_fts_raw(rowid, body) VALUES (?,?)", (mid, body))
            con.execute("INSERT INTO mail_vec(mail_id, embedding, folder) VALUES (?,?,?)", (mid, emb, folder))
        con.execute("INSERT OR REPLACE INTO checkpoint VALUES ('ingest', ?)", (rows[-1][0],))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def counts(con) -> dict:
    return {
        t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in ("mail", "mail_fts", "mail_vec", "checkpoint")
    }


def main() -> None:
    work_dir = os.path.abspath(sys.argv[2])
    os.makedirs(work_dir, exist_ok=True)
    db_path = os.path.join(work_dir, "poc5.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)

    result: dict = {"sqlite": sqlite3.sqlite_version}
    texts = mail_texts(sys.argv[1])
    kiwi = Kiwi()
    t0 = time.perf_counter()
    tokens = [tokenize(kiwi, t) for t in texts]
    secs = time.perf_counter() - t0
    result["kiwi"] = {
        "mails": len(texts),
        "seconds": round(secs, 2),
        "chars_per_s": int(sum(map(len, texts)) / secs),
    }

    con = connect(db_path)
    result["vec_version"] = con.execute("SELECT vec_version()").fetchone()[0]
    rng = np.random.default_rng(0)
    rows = [(i + 1, "inbox" if i % 3 else "sent", texts[i], tokens[i], vec(rng)) for i in range(len(texts))]

    # 1) 한 트랜잭션: 중간 실패 시 네 테이블 모두 되돌려지는지
    try:
        write_batch(con, rows[:50], fail_after=30)
    except RuntimeError:
        pass
    result["after_failed_batch"] = counts(con)
    t0 = time.perf_counter()
    for start in range(0, len(rows), 50):
        write_batch(con, rows[start : start + 50])
    result["write_256_s"] = round(time.perf_counter() - t0, 3)
    result["after_commit"] = counts(con)
    result["checkpoint"] = con.execute("SELECT position FROM checkpoint").fetchone()[0]

    # 2) 키워드: 본문에 있는 명사를 조사를 붙인 꼴로 검색했을 때 Kiwi 색인과 원문 색인의 적중 비교
    nouns = sorted(
        {t.form for text in texts[:80] for t in kiwi.tokenize(text) if t.tag == "NNG" and len(t.form) >= 2}
    )
    random.Random(0).shuffle(nouns)
    kiwi_hits = raw_hits = truth = 0
    for noun in nouns[:40]:
        has_final = (ord(noun[-1]) - 0xAC00) % 28 != 0 if "가" <= noun[-1] <= "힣" else True
        query_tokens = tokenize(kiwi, noun + ("을" if has_final else "를"))  # 조사가 붙은 질의
        # 정답: 어절 앞부분에서 시작하는 출현(“구분해”가 “분해”의 정답이 되지 않게)
        word_start = re.compile(rf"(?:^|[^가-힣A-Za-z0-9]){re.escape(noun)}")
        gold = {r[0] for r in rows if word_start.search(r[2])}
        k = {r[0] for r in con.execute("SELECT rowid FROM mail_fts WHERE mail_fts MATCH ?", (f'"{query_tokens}"',))}
        raw = {r[0] for r in con.execute("SELECT rowid FROM mail_fts_raw WHERE mail_fts_raw MATCH ?", (f'"{noun}"',))}
        truth += len(gold)
        kiwi_hits += len(gold & k)
        raw_hits += len(gold & raw)
    result["keyword_recall_40_nouns"] = {
        "word_start_matches": truth,
        "kiwi_fts": round(kiwi_hits / truth, 3),
        "raw_unicode61_exact_word": round(raw_hits / truth, 3),
    }
    bm = con.execute(
        "SELECT rowid, bm25(mail_fts) FROM mail_fts WHERE mail_fts MATCH ? ORDER BY bm25(mail_fts) LIMIT 3",
        (f'"{tokenize(kiwi, nouns[0])}"',),
    ).fetchall()
    result["bm25_works"] = len(bm) > 0

    # 3) 벡터 KNN: 정확도(numpy 전수 비교와 일치)와 메타데이터 필터
    q = vec(rng)
    knn = con.execute(
        "SELECT mail_id FROM mail_vec WHERE embedding MATCH ? AND k = 10 ORDER BY distance", (q,)
    ).fetchall()
    mat = np.stack([np.frombuffer(r[4], dtype=np.float32) for r in rows])
    exact = (np.argsort(-(mat @ np.frombuffer(q, dtype=np.float32)))[:10] + 1).tolist()
    result["knn_matches_numpy"] = [r[0] for r in knn] == exact
    filtered = con.execute(
        "SELECT mail_id, folder FROM mail_vec WHERE embedding MATCH ? AND k = 10 AND folder = 'sent'", (q,)
    ).fetchall()
    result["knn_metadata_filter_ok"] = len(filtered) == 10 and all(f == "sent" for _, f in filtered)
    con.close()

    # 4) 5만 건 규모 KNN 시간(무작위 벡터)
    big_path = os.path.join(work_dir, "poc5_big.db")
    if os.path.exists(big_path):
        os.remove(big_path)
    big = sqlite3.connect(big_path, isolation_level=None)
    big.enable_load_extension(True)
    sqlite_vec.load(big)
    big.execute(f"CREATE VIRTUAL TABLE v USING vec0(id INTEGER PRIMARY KEY, e float[{DIM}] distance_metric=cosine)")
    t0 = time.perf_counter()
    big.execute("BEGIN")
    big.executemany("INSERT INTO v(id, e) VALUES (?,?)", ((i, vec(rng)) for i in range(1, 50_001)))
    big.execute("COMMIT")
    insert_s = time.perf_counter() - t0
    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        big.execute("SELECT id FROM v WHERE e MATCH ? AND k = 20 ORDER BY distance", (vec(rng),)).fetchall()
        times.append(time.perf_counter() - t0)
    big.close()
    result["vec_50k"] = {
        "insert_s": round(insert_s, 1),
        "db_mib": round(os.path.getsize(big_path) / 2**20),
        "knn_k20_ms_median": round(sorted(times)[2] * 1000, 1),
    }
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
