"""BM25 keyword retrieval over passages with version/status filters."""
import re

from . import extract
from .db import effective_status

YEAR_TOKEN = re.compile(r"^(?:py|cy)[-]?(\d{4})$")


def fts_query(q):
    toks = []
    for t in extract.terms(q):
        m = YEAR_TOKEN.match(t)
        if m:
            t = m.group(1)
        t = t.strip(".-")
        if t:
            toks.append('"' + t.replace('"', "") + '"')
    return " OR ".join(dict.fromkeys(toks))


def search(con, q, payment_year=None, family=None, include_superseded=False, limit=25):
    match = fts_query(q)
    if not match:
        return []
    where, args = ["passages_fts MATCH ?"], [match]
    if payment_year:
        where.append("d.payment_year = ?")
        args.append(int(payment_year))
    if family:
        where.append("d.family = ?")
        args.append(family)
    if not include_superseded:
        where.append("d.superseded_by IS NULL")
    sql = f"""
        SELECT p.id AS passage_id, p.page, p.loc, p.text, d.*, bm25(passages_fts) AS score,
               snippet(passages_fts, 0, '[[', ']]', ' … ', 40) AS snip
        FROM passages_fts
        JOIN passages p ON p.id = passages_fts.rowid
        JOIN documents d ON d.id = p.doc_id
        WHERE {' AND '.join(where)}
        ORDER BY score
        LIMIT ?"""
    args.append(limit)
    out = []
    for r in con.execute(sql, args):
        eff, basis = extract.effective_date(r["text"], r["payment_year"])
        out.append({
            "passage_id": r["passage_id"], "doc_id": r["id"], "title": r["title"], "version_label": r["version_label"],
            "version_no": r["version_no"], "family": r["family"], "payment_year": r["payment_year"],
            "status": effective_status(r), "loc": r["loc"], "page": r["page"], "file_type": r["file_type"],
            "snippet": r["snip"], "score": round(-r["score"], 2),
            "effective_date": eff, "effective_basis": basis,
            "tags": extract.applicability(r["text"], r["family"]),
            "key_dates": extract.key_dates(r["text"])[:4],
        })
    return out
