"""Finding lifecycle: draft -> submitted -> approved | rejected -> (edit) -> submitted ...

Rules enforced here, not in the UI:
  * every citation quote is a verbatim substring of its source passage;
  * only reviewers decide; a reviewer cannot decide on a finding they drafted;
  * rejection requires a reason; approval requires every citation to be marked;
  * only approved findings are exported (see export.py).
"""
from . import embed, extract, glossary
from .db import audit, now


class WorkflowError(ValueError):
    pass


EDITABLE = {"draft", "rejected"}


def passage(con, pid):
    r = con.execute(
        "SELECT p.*, d.title, d.version_label, d.version_no, d.payment_year, d.family, d.superseded_by "
        "FROM passages p JOIN documents d ON d.id=p.doc_id WHERE p.id=?", (pid,)).fetchone()
    if not r:
        raise WorkflowError(f"passage {pid} not found")
    return r


def verify_quote(con, pid, quote):
    q = extract.norm(quote)
    if len(q) < 15:
        raise WorkflowError("Quote is too short to be a meaningful citation (min 15 characters).")
    if q not in passage(con, pid)["text"]:
        raise WorkflowError(f"Quote is not verbatim in the cited passage (passage {pid}). Quotes cannot be reworded.")
    return q


def create_draft(con, user, question, passage_ids):
    if not passage_ids:
        raise WorkflowError("Select at least one passage.")
    rows = [passage(con, int(p)) for p in passage_ids]
    alltext = " ".join(r["text"] for r in rows)
    years = sorted({r["payment_year"] for r in rows if r["payment_year"]})
    eff, basis = extract.effective_date(rows[0]["text"], years[-1] if years else None)
    tags = sorted({t for r in rows for t in extract.applicability(r["text"], r["family"])})
    title = (question or "Finding").strip()[:120]
    fid = con.execute(
        """INSERT INTO findings(title, question, status, effective_date, applicability, analyst, created_at, requirement_text)
           VALUES (?,?,?,?,?,?,?,?)""",
        (title, question, "draft", eff, ", ".join(tags), user["name"], now(), ""),
    ).lastrowid
    pos = 0
    for r in rows:
        for s in pick_quotes(r["text"], question or alltext[:200]):
            q = extract.norm(s)
            if q in r["text"]:
                con.execute("INSERT INTO citations(finding_id, passage_id, quote, position) VALUES (?,?,?,?)",
                            (fid, r["id"], q, pos))
                pos += 1
    audit(con, fid, user["name"], user["role"], "draft_created", None, "draft",
          f"{len(rows)} passages; effective date basis: {basis}")
    con.commit()
    return fid


AI_NOTE = "[AI-drafted from a chat answer: check every statement against the quotes above, then edit or delete this note.]"


def create_draft_from_answer(con, user, chat_id, turn, chat_title=None):
    """Draft from a chat answer: quotes are the spans the answer cited (verbatim, re-checked here);
    the answer text goes into the Requirement field, marked AI-drafted. The evidence summary stays quote-only."""
    from . import answer
    quotes = []
    for pid, q in answer.cited_quotes(turn):
        try:
            quotes.append((pid, verify_quote(con, pid, q)))
        except WorkflowError:
            continue
    if not quotes:
        raise WorkflowError("This answer has no citations that can be used as verbatim quotes, so it can't seed a finding.")
    rows = [passage(con, pid) for pid in dict.fromkeys(p for p, _ in quotes)]
    years = sorted({r["payment_year"] for r in rows if r["payment_year"]})
    eff, basis = extract.effective_date(rows[0]["text"], years[-1] if years else None)
    tags = sorted({t for r in rows for t in extract.applicability(r["text"], r["family"])})
    req = f"{AI_NOTE}\n\n{answer.plain_text(turn['answer'])}"
    question = turn["question"]
    if chat_title and not question.startswith(chat_title[:60]):  # follow-ups ("And for ESRD?") need the opening question
        question = f"{chat_title} / {question}"
    fid = con.execute(
        """INSERT INTO findings(title, question, status, effective_date, applicability, analyst, created_at,
                                requirement_text, ai_assisted) VALUES (?,?,?,?,?,?,?,?,1)""",
        (question.strip()[:120], question, "draft", eff, ", ".join(tags), user["name"], now(), req),
    ).lastrowid
    for pos, (pid, q) in enumerate(quotes):
        con.execute("INSERT INTO citations(finding_id, passage_id, quote, position) VALUES (?,?,?,?)", (fid, pid, q, pos))
    audit(con, fid, user["name"], user["role"], "draft_created", None, "draft",
          f"from chat {chat_id} turn {turn['id']} (model {turn['model']}); {len(quotes)} cited quotes; effective date basis: {basis}")
    con.commit()
    return fid


def pick_quotes(text, question, k=2, max_len=420):
    """Best k sentences for the question: semantic similarity plus a small bonus for shared terms.
    Falls back to term overlap alone when no embedding model is available. Returned in document order."""
    sents = [s if len(s) <= max_len else s[:max_len].rsplit(" ", 1)[0] for s in extract.sentences(text)][:40]
    phrases = glossary.search_terms(question)
    if phrases:  # same CMS-term expansion as search, so quotes use the documents' own vocabulary
        question = f"{question} (CMS terms: {'; '.join(phrases)})"
    sem = embed.sentence_scores(sents, question) if sents else None
    if sem is None:
        return extract.best_sentences(text, question, k, max_len)
    qt = set(extract.terms(question))
    scored = sorted(((float(sem[i]) + 0.05 * len(qt & set(extract.terms(s))), i) for i, s in enumerate(sents)),
                    reverse=True)[:k]
    return [sents[i] for _, i in sorted(scored, key=lambda x: x[1])]


def get(con, fid):
    f = con.execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
    if not f:
        raise WorkflowError("finding not found")
    return f


def citations(con, fid):
    return con.execute(
        """SELECT c.*, p.loc, p.page, p.doc_id, p.text AS passage_text, d.title, d.version_label, d.version_no,
                  d.file_type, d.superseded_by, d.source_url
           FROM citations c JOIN passages p ON p.id=c.passage_id JOIN documents d ON d.id=p.doc_id
           WHERE c.finding_id=? ORDER BY c.position""", (fid,)).fetchall()


def _require_analyst_edit(con, user, fid):
    f = get(con, fid)
    if user["role"] != "analyst":
        raise WorkflowError("Only analysts edit findings.")
    if f["status"] not in EDITABLE:
        raise WorkflowError(f"Finding is {f['status']}; it can only be edited in draft or rejected status.")
    return f


FIELDS = ("title", "effective_date", "applicability", "impact_area", "severity", "requirement_text")


def update(con, user, fid, fields, quotes):
    """fields: dict of FIELDS; quotes: list of (citation_id, quote_text or None to delete)."""
    f = _require_analyst_edit(con, user, fid)
    changed = []
    for k in FIELDS:
        if k in fields and (fields[k] or "") != (f[k] or ""):
            con.execute(f"UPDATE findings SET {k}=? WHERE id=?", (fields[k], fid))
            changed.append(k)
    for cid, text in quotes:
        c = con.execute("SELECT * FROM citations WHERE id=? AND finding_id=?", (cid, fid)).fetchone()
        if not c:
            continue
        if text is None:
            con.execute("DELETE FROM citations WHERE id=?", (cid,))
            changed.append(f"citation {cid} removed")
        else:
            q = verify_quote(con, c["passage_id"], text)
            if q != c["quote"]:
                con.execute("UPDATE citations SET quote=?, correct=NULL WHERE id=?", (q, cid))
                changed.append(f"citation {cid} quote")
    if changed:
        audit(con, fid, user["name"], user["role"], "edited", f["status"], f["status"], "; ".join(changed))
    con.commit()
    return changed


def add_citation(con, user, fid, passage_id, quote):
    _require_analyst_edit(con, user, fid)
    q = verify_quote(con, int(passage_id), quote)
    pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM citations WHERE finding_id=?", (fid,)).fetchone()[0]
    con.execute("INSERT INTO citations(finding_id, passage_id, quote, position) VALUES (?,?,?,?)",
                (fid, int(passage_id), q, pos))
    audit(con, fid, user["name"], user["role"], "edited", None, None, f"citation added from passage {passage_id}")
    con.commit()


def submit(con, user, fid):
    f = _require_analyst_edit(con, user, fid)
    cits = citations(con, fid)
    if not cits:
        raise WorkflowError("A finding needs at least one citation.")
    for c in cits:  # re-verify at submit time
        verify_quote(con, c["passage_id"], c["quote"])
    if not (f["requirement_text"] or "").strip():
        raise WorkflowError("Write the requirement (analyst interpretation) before submitting.")
    if not (f["effective_date"] or "").strip():
        raise WorkflowError("Effective date is required (verify against the cited source).")
    rework = f["rework_count"] + (1 if f["status"] == "rejected" else 0)
    con.execute("UPDATE findings SET status='submitted', submitted_at=?, rework_count=? WHERE id=?",
                (now(), rework, fid))
    con.execute("UPDATE citations SET correct=NULL WHERE finding_id=?", (fid,))
    audit(con, fid, user["name"], user["role"], "resubmitted" if f["status"] == "rejected" else "submitted",
          f["status"], "submitted")
    con.commit()


def decide(con, user, fid, decision, marks, omission_flag, omission_note, reason):
    """marks: {citation_id: True/False}."""
    f = get(con, fid)
    if user["role"] != "reviewer":
        raise WorkflowError("Only compliance reviewers approve or reject.")
    if f["status"] != "submitted":
        raise WorkflowError(f"Finding is {f['status']}; only submitted findings can be decided.")
    if user["name"].strip().lower() == f["analyst"].strip().lower():
        raise WorkflowError("A reviewer cannot decide on a finding they drafted.")
    if decision not in ("approved", "rejected"):
        raise WorkflowError("decision must be approved or rejected")
    cits = citations(con, fid)
    if any(c["id"] not in marks for c in cits):
        raise WorkflowError("Mark every citation correct or incorrect before deciding.")
    reason = (reason or "").strip()
    if decision == "rejected" and not reason:
        raise WorkflowError("A rejection needs a reason.")
    if decision == "approved" and (omission_flag or not all(marks[c["id"]] for c in cits)):
        raise WorkflowError("Cannot approve with an incorrect citation or a material omission; reject with a reason.")
    for c in cits:
        con.execute("UPDATE citations SET correct=? WHERE id=?", (1 if marks[c["id"]] else 0, c["id"]))
    ts = now()
    con.execute(
        """UPDATE findings SET status=?, reviewer=?, decided_at=?, approved_at=?, reject_reason=?,
                  omission_flag=?, omission_note=? WHERE id=?""",
        (decision, user["name"], ts, ts if decision == "approved" else None,
         reason if decision == "rejected" else f["reject_reason"], 1 if omission_flag else 0, omission_note, fid))
    con.execute(
        """INSERT INTO decisions(finding_id, decision, reviewer, at, citations_total, citations_correct, omission_flag, reason)
           VALUES (?,?,?,?,?,?,?,?)""",
        (fid, decision, user["name"], ts, len(cits), sum(1 for c in cits if marks[c["id"]]), 1 if omission_flag else 0,
         reason or None))
    audit(con, fid, user["name"], user["role"], decision, "submitted", decision,
          reason or ("omission: " + omission_note if omission_flag else None))
    con.commit()
