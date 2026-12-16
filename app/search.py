"""Passage retrieval with version/status filters.

Modes:
  keyword   BM25 over SQLite FTS5 (exact terms, stemmed)
  semantic  cosine similarity on local embeddings (finds paraphrases)
  hybrid    reciprocal-rank fusion of both (default)
"""
import os
import re

from . import embed, extract, glossary
from .db import effective_status

YEAR_TOKEN = re.compile(r"^(?:py|cy)[-]?(\d{4})$")
MODES = ("hybrid", "keyword", "semantic")
RRF_K = 60          # standard reciprocal-rank-fusion constant
# Keyword vs meaning rank weight in hybrid fusion. When glossary phrases were added the keyword list carries exact
# CMS terminology, so it is weighted up; otherwise both lists count equally. Chosen on paraphrase_eval.json "questions".
KEYWORD_WEIGHT = float(os.environ.get("CRIA_KEYWORD_WEIGHT", "1.0"))
KEYWORD_WEIGHT_GLOSSARY = float(os.environ.get("CRIA_KEYWORD_WEIGHT_GLOSSARY", "2.0"))
CANDIDATES = 50     # per retriever, before fusion


def fts_query(q, phrases=()):
    """OR of the question's terms plus any glossary phrases (quoted, so they match as phrases)."""
    toks = ['"' + re.sub(r"[^\w\s]", " ", p).strip() + '"' for p in phrases]
    for t in extract.terms(q):
        m = YEAR_TOKEN.match(t)
        if m:
            t = m.group(1)
        t = t.strip(".-")
        if t:
            toks.append('"' + t.replace('"', "") + '"')
    return " OR ".join(dict.fromkeys(toks))


def _filters(payment_year, family, include_superseded):
    where, args = [], []
    if payment_year:
        where.append("d.payment_year = ?")
        args.append(int(payment_year))
    if family:
        where.append("d.family = ?")
        args.append(family)
    if not include_superseded:
        where.append("d.superseded_by IS NULL")
    return where, args


def keyword_hits(con, q, where, args, limit, phrases=()):
    """[(passage_id, bm25 score (higher is better), snippet)]."""
    match = fts_query(q, phrases)
    if not match:
        return []
    sql = f"""SELECT p.id, bm25(passages_fts) AS score, snippet(passages_fts, 0, '[[', ']]', ' … ', 40) AS snip
              FROM passages_fts JOIN passages p ON p.id = passages_fts.rowid JOIN documents d ON d.id = p.doc_id
              WHERE {' AND '.join(['passages_fts MATCH ?'] + where)} ORDER BY score LIMIT ?"""
    return [(r[0], -r[1], r[2]) for r in con.execute(sql, [match] + args + [limit])]


def semantic_hits(con, q, where, args, limit):
    """[(passage_id, cosine similarity)] within the filters."""
    sql = "SELECT p.id FROM passages p JOIN documents d ON d.id = p.doc_id" + (f" WHERE {' AND '.join(where)}" if where else "")
    allowed = [r[0] for r in con.execute(sql, args)] if where else None
    return embed.rank(con, q, allowed, limit)


SEMANTIC_SNIPPETS = 5  # sentence-level ranking costs model calls; do it for the top few meaning-only hits


def _semantic_snippet(text, q, rank_sentences=True):
    """Best-matching sentence(s) for a passage found by meaning rather than shared words."""
    sents = extract.sentences(text) or [text]
    scores = embed.sentence_scores(sents[:40], q) if rank_sentences else None
    if scores is None:
        best = sents[:1]
    else:
        top = sorted(range(len(scores)), key=lambda i: -scores[i])[:2]
        best = [sents[i] for i in sorted(top)]
    snip = " … ".join(s[:300] for s in best)
    for t in sorted(set(extract.terms(q)), key=len, reverse=True):
        if len(t) > 3:
            snip = re.sub(rf"(?i)\b({re.escape(t)}\w*)", r"[[\1]]", snip)
    return snip


YEAR_RE = re.compile(r"\b(?:PY|CY)?\s?(20[1-3]\d)\b", re.I)
YEAR_WEIGHT = float(os.environ.get("CRIA_YEAR_WEIGHT", "1.0"))


def years_in(q):
    """Payment years named in a question ("PY2027", "CY 2026", "2025"); used to favour those years' documents."""
    return sorted({int(y) for y in YEAR_RE.findall(q or "")})


def search(con, q, payment_year=None, family=None, include_superseded=False, limit=25, mode="hybrid",
           use_glossary=True):
    if not (q or "").strip():
        return []
    mode = mode if mode in MODES else "hybrid"
    if mode != "keyword" and not embed.status()["available"]:
        mode = "keyword"  # graceful fallback; the UI shows embed.status()
    where, args = _filters(payment_year, family, include_superseded)
    phrases = glossary.search_terms(q) if use_glossary else []
    sem_q = f"{q} (CMS terms: {'; '.join(phrases)})" if phrases else q
    n = CANDIDATES if mode == "hybrid" else limit
    kw = keyword_hits(con, q, where, args, n, phrases) if mode != "semantic" else []
    sem = semantic_hits(con, sem_q, where, args, n) if mode != "keyword" else []
    kw_rank = {pid: i for i, (pid, _, _) in enumerate(kw)}
    sem_rank = {pid: i for i, (pid, _) in enumerate(sem)}
    kw_info = {pid: (score, snip) for pid, score, snip in kw}
    sim = dict(sem)

    fused = {}
    kw_w = KEYWORD_WEIGHT_GLOSSARY if phrases else KEYWORD_WEIGHT
    for pid in set(kw_rank) | set(sem_rank):
        fused[pid] = sum(w / (RRF_K + 1 + r[pid]) for r, w in ((kw_rank, kw_w), (sem_rank, 1.0)) if pid in r)
    years = [] if payment_year else years_in(q)
    if years and fused:
        # The same rule text repeats in every year's notice; a year named in the question decides between them.
        # Counts as a top-ranked hit in one more list, so it breaks ties without overriding relevance.
        ids = list(fused)
        in_year = {r[0] for r in con.execute(
            f"SELECT p.id FROM passages p JOIN documents d ON d.id=p.doc_id WHERE p.id IN ({','.join('?' * len(ids))}) "
            f"AND d.payment_year IN ({','.join('?' * len(years))})", ids + years)}
        for pid in in_year:
            fused[pid] += YEAR_WEIGHT / (RRF_K + 1)
    order = sorted(fused, key=lambda p: -fused[p])[:limit]
    if not order:
        return []

    rows = {r["passage_id"]: r for r in con.execute(
        f"""SELECT p.id AS passage_id, p.page, p.loc, p.text, d.* FROM passages p JOIN documents d ON d.id = p.doc_id
            WHERE p.id IN ({','.join('?' * len(order))})""", order)}
    out, sem_snips = [], 0
    for pid in order:
        r = rows[pid]
        matched = "both" if pid in kw_rank and pid in sem_rank else ("keyword" if pid in kw_rank else "semantic")
        if pid in kw_info:
            snip = kw_info[pid][1]
        else:
            snip = _semantic_snippet(r["text"], sem_q, rank_sentences=sem_snips < SEMANTIC_SNIPPETS)
            sem_snips += 1
        eff, basis = extract.effective_date(r["text"], r["payment_year"])
        out.append({
            "passage_id": pid, "doc_id": r["id"], "title": r["title"], "version_label": r["version_label"],
            "version_no": r["version_no"], "family": r["family"], "payment_year": r["payment_year"],
            "status": effective_status(r), "loc": r["loc"], "page": r["page"], "file_type": r["file_type"],
            "snippet": snip, "match": matched, "mode": mode,
            "score": round(kw_info[pid][0], 2) if pid in kw_info else None,
            "similarity": round(sim[pid], 3) if pid in sim else None,
            "effective_date": eff, "effective_basis": basis,
            "tags": extract.applicability(r["text"], r["family"]),
            "key_dates": extract.key_dates(r["text"])[:4],
        })
    return out
