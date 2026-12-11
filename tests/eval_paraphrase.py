"""Compare search modes on paraphrased questions.

    python -m tests.eval_paraphrase          # prints hit@5 / hit@10 per mode, and the rank of the first correct passage
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import connect  # noqa: E402
from app.search import MODES, search  # noqa: E402

EVAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paraphrase_eval.json")


def first_hit_rank(con, q, answer, mode, k=10):
    texts = {r[0]: r[1] for r in con.execute("SELECT id, text FROM passages")}
    for i, r in enumerate(search(con, q, mode=mode, limit=k), start=1):
        if re.search(answer, texts[r["passage_id"]], re.I):
            return i
    return None


def run(con=None, k=10):
    con = con or connect()
    qs = json.load(open(EVAL))["questions"]
    ranks = {m: [first_hit_rank(con, x["q"], x["answer"], m, k) for x in qs] for m in MODES}
    summary = {m: {"hit@5": sum(1 for r in ranks[m] if r and r <= 5), "hit@10": sum(1 for r in ranks[m] if r),
                   "n": len(qs)} for m in MODES}
    return qs, ranks, summary


if __name__ == "__main__":
    qs, ranks, summary = run()
    print(f"{'question':70} " + " ".join(f"{m:>9}" for m in MODES))
    for i, x in enumerate(qs):
        print(f"{x['q'][:70]:70} " + " ".join(f"{(ranks[m][i] or '-'):>9}" for m in MODES))
    for m in MODES:
        s = summary[m]
        print(f"{m:9} hit@5 {s['hit@5']}/{s['n']}  hit@10 {s['hit@10']}/{s['n']}")
