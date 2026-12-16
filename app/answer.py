"""Chat answers: Claude writes an answer from retrieved CMS passages, with citations the API checks.

Each turn re-runs hybrid search, sends the top passages as citable documents, and asks Claude to answer
only from them. The API's citations feature returns, for every cited claim, the exact text it relied on
and which passage it came from, so every citation is a verbatim span of a stored passage.

Earlier turns are passed as plain text for context, not replayed as assistant messages: each request
stands alone, and the documents are always the ones retrieved for the current question.

Credentials: `ant auth login` or ANTHROPIC_API_KEY. Without them the chat page says answers are off;
search, findings and export are unaffected.
"""
import json
import os

from . import extract, search
from .db import audit, effective_status, now

MODEL = os.environ.get("CRIA_ANSWER_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("CRIA_ANSWER_EFFORT", "high")
PASSAGES = int(os.environ.get("CRIA_ANSWER_PASSAGES", "8"))
HISTORY_TURNS = 3

SYSTEM = """You answer questions for risk adjustment analysts and compliance reviewers at a Medicare \
Advantage / PACE organization. You are given numbered passages from official CMS documents \
(Advance Notices, Rate Announcements, CMS-HCC model software descriptions, HPMS memos).

Answer only from those passages. Cite the passage behind every factual statement. If the passages \
do not answer the question, or only answer part of it, say so plainly and say what is missing; do \
not fill gaps from general knowledge. Where passages from different payment years or versions \
disagree, say which says what. Note a superseded passage as superseded.

Where the passages give them, state effective dates and payment years, and who the rule applies to \
(for example CMS-HCC, ESRD, RxHCC, PACE, D-SNP). Use CMS's own terms. Say "diagnoses" or "CCs" for \
conditions, not "chronic HCCs".

Write for an expert: lead with the direct answer in one or two sentences, then the supporting \
detail. Keep it short. Plain prose or a short list; no headings. Your answer is a starting point \
for an analyst; compliance makes the interpretation."""

_client = None
_client_error = None


def client():
    global _client, _client_error
    if _client is None and _client_error is None:
        try:
            import anthropic
            c = anthropic.Anthropic()
            if not (c.api_key or c.auth_token or c.credentials):
                raise RuntimeError("no Anthropic credentials found. Run `ant auth login`, or set ANTHROPIC_API_KEY, then restart the app")
            _client = c
        except Exception as e:  # package missing, or no credentials configured
            _client_error = f"{type(e).__name__}: {str(e).strip().splitlines()[-1][:300] if str(e).strip() else ''}"
    return _client


def status():
    return {"model": MODEL, "available": client() is not None, "error": _client_error}


class AnswerError(RuntimeError):
    pass


def _passages(con, hits):
    out = []
    for h in hits:
        r = con.execute("SELECT p.text, d.title, d.version_label, d.payment_year, d.issued_status, d.superseded_by "
                        "FROM passages p JOIN documents d ON d.id=p.doc_id WHERE p.id=?", (h["passage_id"],)).fetchone()
        out.append({**h, "text": r["text"], "status": effective_status(r)})
    return out


def _documents(passages):
    docs = []
    for i, p in enumerate(passages, 1):
        meta = [p["version_label"], f"PY{p['payment_year']}" if p["payment_year"] else None, p["loc"], p["status"]]
        docs.append({
            "type": "document",
            "source": {"type": "text", "media_type": "text/plain", "data": p["text"]},
            "title": f"[{i}] {p['title']}",
            "context": " · ".join(m for m in meta if m),
            "citations": {"enabled": True},
        })
    return docs


def _history_text(history):
    if not history:
        return None
    lines = ["Earlier in this conversation (for context only; cite only the passages above):"]
    for t in history[-HISTORY_TURNS:]:
        lines.append(f"Q: {t['question']}\nA: {plain_text(t['answer'])}")
    return "\n\n".join(lines)


def plain_text(segments):
    return "".join(s["text"] for s in segments).strip()


def parse(response, passages):
    """Content blocks -> segments [{text, cites: [{n, pid, quote}]}]. Citations point at the numbered passages."""
    segments = []
    for b in response.content:
        if b.type != "text":
            continue  # thinking, fallback markers
        cites = []
        for c in getattr(b, "citations", None) or []:
            i = getattr(c, "document_index", None)
            if i is None or not 0 <= i < len(passages):
                continue
            cites.append({"n": i + 1, "pid": passages[i]["passage_id"], "quote": c.cited_text.strip()})
        segments.append({"text": b.text, "cites": cites})
    return segments


def ask(con, user, chat_id, question, history, py=None, family=None, include_superseded=False):
    """Retrieve, ask Claude, store the turn. Returns the new turn id."""
    c = client()
    if c is None:
        raise AnswerError(f"Chat answers are off: {_client_error}")
    question = question.strip()
    if not question:
        raise AnswerError("Type a question.")
    # follow-ups are often short ("what about ESRD?"), so search with the previous question too
    search_q = f"{history[-1]['question']} {question}" if history else question
    hits = search.search(con, search_q, py, family, include_superseded, limit=PASSAGES)
    if not hits:
        raise AnswerError("No passages matched, so there is nothing to answer from. Try other wording or fewer filters.")
    passages = _passages(con, hits)

    content = _documents(passages)
    hist = _history_text(history)
    if hist:
        content.append({"type": "text", "text": hist})
    content.append({"type": "text", "text": f"Question: {question}"})

    import anthropic
    try:
        resp = c.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            output_config={"effort": EFFORT},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if Claude declines, the API retries on a fallback model
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.AuthenticationError:
        raise AnswerError("The Anthropic API rejected the credentials. Run `ant auth login` or check ANTHROPIC_API_KEY.")
    except anthropic.RateLimitError:
        raise AnswerError("The Anthropic API is rate limiting requests. Wait a minute and ask again.")
    except anthropic.APIStatusError as e:
        raise AnswerError(f"Anthropic API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise AnswerError("Could not reach the Anthropic API. Check the internet connection or proxy.")
    except TypeError as e:  # SDK could not resolve credentials
        raise AnswerError(f"Chat answers are off: {e}")

    if resp.stop_reason == "refusal":
        segments = [{"text": "Claude declined to answer this question. Use the passages below or rephrase.", "cites": []}]
    else:
        segments = parse(resp, passages)
        if resp.stop_reason == "max_tokens":
            segments.append({"text": "\n\n[Answer cut off at the length limit.]", "cites": []})

    sources = [{"n": i, "pid": p["passage_id"], "doc_id": p["doc_id"], "title": p["title"],
                "version_label": p["version_label"], "payment_year": p["payment_year"], "loc": p["loc"],
                "page": p["page"], "file_type": p["file_type"], "status": p["status"],
                "effective_date": p["effective_date"], "effective_basis": p["effective_basis"], "tags": p["tags"]}
               for i, p in enumerate(passages, 1)]
    u = resp.usage
    tid = con.execute(
        "INSERT INTO chat_turns(chat_id, question, answer_json, sources_json, model, stop_reason, input_tokens, output_tokens, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (chat_id, question, json.dumps(segments), json.dumps(sources), resp.model, resp.stop_reason,
         u.input_tokens, u.output_tokens, now())).lastrowid
    audit(con, None, user["name"], user["role"], "chat_answer", None, None,
          f"chat {chat_id} turn {tid}; model {resp.model}; {len(passages)} passages; {u.input_tokens}+{u.output_tokens} tokens")
    con.commit()
    return tid


def new_chat(con, user, question, py=None, family=None, include_superseded=False):
    cid = con.execute("INSERT INTO chats(user, title, payment_year, family, include_superseded, created_at) VALUES (?,?,?,?,?,?)",
                      (user["name"], question.strip()[:120], py, family, int(bool(include_superseded)), now())).lastrowid
    con.commit()
    return cid


def turns(con, chat_id):
    out = []
    for r in con.execute("SELECT * FROM chat_turns WHERE chat_id=? ORDER BY id", (chat_id,)):
        out.append({**dict(r), "answer": json.loads(r["answer_json"]), "sources": json.loads(r["sources_json"])})
    return out


def cited_quotes(turn):
    """(passage_id, quote) pairs the answer cited, deduplicated, in answer order; short or non-verbatim spans dropped."""
    seen, out = set(), []
    for s in turn["answer"]:
        for c in s["cites"]:
            q = extract.norm(c["quote"])
            if len(q) >= 15 and (c["pid"], q) not in seen:
                seen.add((c["pid"], q))
                out.append((c["pid"], q))
    return out
