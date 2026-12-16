"""Chat answers, with a fake Anthropic client (no network, no key).

Checks what the app controls: what is sent (cited documents, system prompt, fallbacks), how cited spans
map back to passages, refusals, credentials-missing behaviour, and that drafting from an answer keeps the
evidence summary verbatim while marking the requirement AI-drafted.
"""
import io
import re
from types import SimpleNamespace as NS

import pytest
from openpyxl import load_workbook

from tests.test_acceptance import client, con  # noqa: F401  (shared temp database and fixtures)
from app import answer, workflow
from app.db import connect


class FakeMessages:
    def __init__(self, script):
        self.script, self.calls = script, []

    def create(self, **kw):
        self.calls.append(kw)
        return self.script(kw)


def install(monkeypatch, script):
    fake = FakeMessages(script)
    monkeypatch.setattr(answer, "_client", NS(beta=NS(messages=fake)))
    monkeypatch.setattr(answer, "_client_error", None)
    return fake


def docs_of(kw):
    return [b for b in kw["messages"][0]["content"] if b["type"] == "document"]


def span(text, n=80):
    """A verbatim span from the middle of a passage, as the citations feature would return it."""
    i = max(0, len(text) // 3)
    return text[i:i + n]


def cite_first_two(kw):
    d = docs_of(kw)
    s0, s1 = span(d[0]["source"]["data"]), span(d[1]["source"]["data"])
    return NS(model="claude-opus-5-5", stop_reason="end_turn", usage=NS(input_tokens=5000, output_tokens=300), content=[
        NS(type="thinking", thinking=""),
        NS(type="text", text="The **normalization factor** changes for 2027", citations=[
            NS(type="char_location", document_index=0, cited_text=s0)]),
        NS(type="text", text=", and the passages also say this", citations=[
            NS(type="char_location", document_index=1, cited_text=s1),
            NS(type="char_location", document_index=0, cited_text=s0)]),
        NS(type="text", text=". They do not give a date for X.", citations=None)])


def test_chat_off_without_credentials(monkeypatch):
    monkeypatch.setattr(answer, "_client", None)
    monkeypatch.setattr(answer, "_client_error", "RuntimeError: no Anthropic credentials found")
    c = client("Nia", "analyst")
    page = c.get("/chat").text
    assert "Chat answers are off" in page and "no Anthropic credentials" in page
    r = c.post("/chat", data={"q": "normalization factor"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert 'name="pid"' in c.get("/", params={"q": "normalization factor"}).text  # search unaffected


def test_ask_sends_cited_passages_and_renders_citations(monkeypatch):
    fake = install(monkeypatch, cite_first_two)
    c = client("Ana", "analyst")
    r = c.post("/chat", data={"q": "What is the PY2027 normalization factor?", "py": "2027"}, follow_redirects=False)
    assert r.status_code == 303 and "/chat/" in r.headers["location"] and "err=" not in r.headers["location"]
    kw = fake.calls[-1]
    assert kw["model"] == "claude-opus-5-5" and kw["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in kw["betas"]
    assert "Answer only from those passages" in kw["system"]
    d = docs_of(kw)
    assert 0 < len(d) <= answer.PASSAGES and all(x["citations"] == {"enabled": True} for x in d)
    assert all("PY2027" in x["context"] for x in d)  # payment-year filter applied to retrieval
    assert kw["messages"][0]["content"][-1]["text"].startswith("Question: ")
    page = c.get(r.headers["location"].split("#")[0]).text
    assert "AI-written answer" in page and "<b>normalization factor</b>" in page
    assert re.search(r'<sup class="cn"><a href="/passage/\d+\?hl=[^"]+"', page)
    assert page.count("<sup class=\"cn\">") == 3  # [1] · [2][1]: one link per passage per sentence
    assert "2 cited" in page and "Draft finding from this answer" in page


def test_cited_spans_are_verbatim_passage_text(monkeypatch):
    install(monkeypatch, cite_first_two)
    db = connect()
    cid = answer.new_chat(db, {"name": "Ana"}, "normalization factor")
    tid = answer.ask(db, {"name": "Ana", "role": "analyst"}, cid, "normalization factor", [])
    t = next(t for t in answer.turns(db, cid) if t["id"] == tid)
    for s in t["answer"]:
        for x in s["cites"]:
            text = db.execute("SELECT text FROM passages WHERE id=?", (x["pid"],)).fetchone()[0]
            assert x["quote"] in text
            assert x["pid"] == t["sources"][x["n"] - 1]["pid"]
    assert db.execute("SELECT COUNT(*) FROM audit WHERE action='chat_answer' AND detail LIKE ?", (f"chat {cid} %",)).fetchone()[0] == 1


def test_follow_up_carries_context_and_searches_with_previous_question(monkeypatch):
    fake = install(monkeypatch, cite_first_two)
    seen = []
    real = answer.search.search
    monkeypatch.setattr(answer.search, "search", lambda con, q, *a, **k: seen.append(q) or real(con, q, *a, **k))
    c = client("Ana", "analyst")
    loc = c.post("/chat", data={"q": "What is the PY2027 normalization factor?"}, follow_redirects=False).headers["location"]
    cid = int(loc.split("/chat/")[1].split("#")[0])
    r = c.post(f"/chat/{cid}", data={"q": "And for ESRD?"}, follow_redirects=False)
    assert "err=" not in r.headers["location"]
    assert seen[-1] == "What is the PY2027 normalization factor? And for ESRD?"
    blocks = fake.calls[-1]["messages"][0]["content"]
    hist = [b["text"] for b in blocks if b["type"] == "text" and b["text"].startswith("Earlier in this conversation")]
    assert hist and "Q: What is the PY2027 normalization factor?" in hist[0] and "A: The **normalization factor**" in hist[0]
    assert len(fake.calls[-1]["messages"]) == 1  # earlier turns sent as context text, not replayed as assistant turns
    assert c.get(f"/chat/{cid}").text.count('class="turn"') == 2


def test_refusal_is_shown_not_crashed(monkeypatch):
    install(monkeypatch, lambda kw: NS(model="claude-opus-5-5", stop_reason="refusal",
                                       usage=NS(input_tokens=10, output_tokens=0), content=[]))
    c = client("Ana", "analyst")
    loc = c.post("/chat", data={"q": "normalization factor"}, follow_redirects=False).headers["location"]
    page = c.get(loc.split("#")[0]).text
    assert "declined to answer" in page and "Draft finding from this answer" not in page


def test_draft_from_answer_keeps_evidence_verbatim_and_marks_ai(monkeypatch):
    install(monkeypatch, cite_first_two)
    ana, rex = client("Wendy", "analyst"), client("Carl", "reviewer")
    loc = ana.post("/chat", data={"q": "What is the PY2027 normalization factor?"}, follow_redirects=False).headers["location"]
    cid, tid = map(int, re.match(r"/chat/(\d+)#t(\d+)", loc).groups())
    assert "err=" in rex.post(f"/chat/{cid}/turns/{tid}/finding", follow_redirects=False).headers["location"]
    r = ana.post(f"/chat/{cid}/turns/{tid}/finding", follow_redirects=False)
    fid = int(r.headers["location"].split("/findings/")[1].split("?")[0])
    db = connect()
    f = workflow.get(db, fid)
    cits = workflow.citations(db, fid)
    assert f["ai_assisted"] == 1 and f["requirement_text"].startswith(workflow.AI_NOTE)
    assert "The **normalization factor** changes for 2027" in f["requirement_text"]
    assert len(cits) == 2  # duplicate [1] span stored once
    for x in cits:
        assert x["quote"] in db.execute("SELECT text FROM passages WHERE id=?", (x["passage_id"],)).fetchone()[0]
    assert "AI-assisted" in ana.get(f"/findings/{fid}").text
    # normal two-step approval still applies, and the export flags the AI-assisted requirement
    ana.post(f"/findings/{fid}/edit", data={"requirement_text": f["requirement_text"], "effective_date": "January 1, 2027",
                                            "then_submit": "1"})
    ids = re.findall(r'name="cit_(\d+)"', rex.get(f"/findings/{fid}").text)
    r = rex.post(f"/findings/{fid}/decide", data={"decision": "approved", **{f"cit_{i}": "1" for i in set(ids)}},
                 follow_redirects=False)
    assert "approved" in r.headers["location"]
    ws = load_workbook(io.BytesIO(rex.get("/export.xlsx").content))["Work items"]
    head = [c.value for c in ws[1]]
    row = next(r for r in ws.iter_rows(values_only=True) if r[0] == f"RI-{fid:04d}")
    assert row[head.index("AI-assisted requirement")] == "yes"


def test_uncitable_answer_cannot_seed_a_finding(monkeypatch):
    install(monkeypatch, lambda kw: NS(model="claude-opus-5-5", stop_reason="end_turn",
                                       usage=NS(input_tokens=10, output_tokens=5), content=[
        NS(type="text", text="Answer", citations=[NS(type="char_location", document_index=0, cited_text="not in it at all, invented")]),
        NS(type="text", text=" more", citations=[NS(type="char_location", document_index=99, cited_text="out of range index")])]))
    ana = client("Ana", "analyst")
    loc = ana.post("/chat", data={"q": "normalization factor"}, follow_redirects=False).headers["location"]
    cid, tid = map(int, re.match(r"/chat/(\d+)#t(\d+)", loc).groups())
    r = ana.post(f"/chat/{cid}/turns/{tid}/finding", follow_redirects=False)
    assert "err=" in r.headers["location"] and "verbatim" in r.headers["location"]
