"""PoC-4: KURE-v3를 Windows에서 sdpa로 로드하고, 1024차원 축소와 속도·VRAM을 측정한다.

실행: .venv\\Scripts\\python.exe poc\\poc4_kure.py <PST 경로>

샘플 PST 본문을 텍스트로 바꿔 문서 임베딩 속도를 잰다. 화면에는 측정값만 출력한다.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time

import pypff
import torch
from sentence_transformers import SentenceTransformer

sys.path.insert(0, os.path.dirname(__file__))
from poc1_pypff import PR_HTML, PR_RTF_COMPRESSED, as_bytes, entries, rtf_result  # noqa: E402

MODEL = "nlpai-lab/KURE-v3"
CARD_QUERY = "훈민정음은 언제 만들어졌나요?"
CARD_DOCS = [
    "세종대왕은 1443년에 훈민정음을 창제하고 1446년에 이를 반포하였다.",
    "김치는 배추나 무를 소금에 절인 뒤 고춧가루와 젓갈을 넣어 발효시킨 음식이다.",
    "한라산은 해발 1,947m로 남한에서 가장 높은 산이며 제주도 중앙에 자리한다.",
]
CARD_SCORES = [0.5386, 0.0152, -0.0211]  # 모델 카드(flash_attention_2, 2048차원) 값


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(style|script|head)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(s)).strip()


def mail_texts(pst_path: str) -> list[str]:
    f = pypff.file()
    f.open(os.path.abspath(pst_path))
    texts: list[str] = []

    def walk(folder):
        for i in range(folder.number_of_sub_messages):
            m = folder.get_sub_message(i)
            p = entries(m)
            raw_html = as_bytes(p, PR_HTML)
            if raw_html:
                body = html_to_text(raw_html.decode("utf-8", errors="replace"))
            else:
                info, body = rtf_result(as_bytes(p, PR_RTF_COMPRESSED))
                if info.get("kind") == "fromhtml":
                    body = html_to_text(body)
            texts.append(f"{m.subject or ''}\n{body}")
        for sub in folder.sub_folders:
            walk(sub)

    walk(f.root_folder)
    f.close()
    return texts


def gib(n: int) -> float:
    return round(n / 2**30, 2)


def main() -> None:
    result: dict = {
        "torch": torch.__version__,
        "gpu": torch.cuda.get_device_name(0),
        "dtype": "bfloat16",
    }
    texts = mail_texts(sys.argv[1])

    torch.cuda.reset_peak_memory_stats()
    t0 = time.perf_counter()
    model = SentenceTransformer(
        MODEL,
        device="cuda",
        model_kwargs={"attn_implementation": "sdpa", "torch_dtype": torch.bfloat16},
    )
    result["load_s"] = round(time.perf_counter() - t0, 1)
    result["vram_after_load_gib"] = gib(torch.cuda.memory_allocated())
    result["attn_impl"] = getattr(model[0].auto_model.config, "_attn_implementation", None)
    result["default_max_seq_length"] = model.max_seq_length

    # 1) 모델 카드 예시 재현(로드가 올바른지), 1024차원 축소 시 순위 유지
    q = model.encode_query(CARD_QUERY, convert_to_tensor=True)
    d = model.encode_document(CARD_DOCS, convert_to_tensor=True)
    full = model.similarity(q, d)[0].float().tolist()
    q1 = torch.nn.functional.normalize(q[:1024].float(), dim=-1)
    d1 = torch.nn.functional.normalize(d[:, :1024].float(), dim=-1)
    trunc = (d1 @ q1).tolist()
    result["card_check"] = {
        "dim": int(q.shape[-1]),
        "scores_2048": [round(x, 4) for x in full],
        "card_scores": CARD_SCORES,
        "max_abs_diff": round(max(abs(a - b) for a, b in zip(full, CARD_SCORES, strict=True)), 4),
        "scores_1024": [round(x, 4) for x in trunc],
        "same_ranking_1024": sorted(range(3), key=lambda i: -full[i]) == sorted(range(3), key=lambda i: -trunc[i]),
    }

    # truncate_dim 옵션으로 로드한 것과 같은 결과인지(실사용 경로)
    model.truncate_dim = 1024
    v = model.encode_document(CARD_DOCS[:1])
    result["truncate_dim_output_shape"] = list(v.shape)

    # 2) 샘플 메일 토큰 길이
    tok = model.tokenizer
    lengths = sorted(len(tok(t, add_special_tokens=True)["input_ids"]) for t in texts)
    pct = lambda p: lengths[min(len(lengths) - 1, int(len(lengths) * p))]  # noqa: E731
    result["mail_tokens"] = {"n": len(lengths), "p50": pct(0.5), "p90": pct(0.9), "p99": pct(0.99), "max": lengths[-1]}

    # 3) 최대 길이별 문서 임베딩 속도와 최대 VRAM
    runs = []
    for max_len in (512, 1024, 2048, 4096):
        model.max_seq_length = max_len
        for batch in (16, 8, 4, 2, 1):
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
            try:
                torch.cuda.synchronize()
                t0 = time.perf_counter()
                model.encode_document(texts, batch_size=batch)
                torch.cuda.synchronize()
                secs = time.perf_counter() - t0
                runs.append(
                    {
                        "max_seq_length": max_len,
                        "batch": batch,
                        "seconds": round(secs, 1),
                        "docs_per_s": round(len(texts) / secs, 1),
                        "peak_vram_gib": gib(torch.cuda.max_memory_allocated()),
                    }
                )
                break
            except torch.OutOfMemoryError:
                runs.append({"max_seq_length": max_len, "batch": batch, "oom": True})
    result["throughput"] = runs

    # 4) 질문 임베딩 지연(검색 시 1건)
    model.max_seq_length = 512
    model.encode_query("지난달 예산 회의 결과 공유된 메일")
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(20):
        model.encode_query("지난달 예산 회의 결과 공유된 메일")
    torch.cuda.synchronize()
    result["query_latency_ms"] = round((time.perf_counter() - t0) * 1000 / 20, 1)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
