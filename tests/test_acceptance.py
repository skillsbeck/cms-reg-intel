"""Acceptance tests mapped to spec.json must-haves and reject_if lines.

Runs against a temporary copy of the ingested database (run `python -m app.ingest` first).
    python -m pytest -q tests
"""
import io
import os
import shutil
import sqlite3
import tempfile
from urllib.parse import urlparse

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
TMP = tempfile.mkdtemp()
shutil.copytree(SRC, TMP, dirs_exist_ok=True, ignore=shutil.ignore_patterns("models"))
os.environ["CRIA_DATA"] = TMP
os.environ.setdefault("CRIA_MODEL_DIR", os.path.join(SRC, "models"))  # reuse the downloaded model, don't copy it

from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

from app import extract, ingest, workflow  # noqa: E402
from app.db import connect  # noqa: E402
from app.main import app  # noqa: E402

Q = "normalization factor PY2027"


def client(name, role):
    c = TestClient(app)
    c.post("/login", data={"name": name, "role": role}, follow_redirects=False)
    return c


@pytest.fixture(scope="module")
def con():
    return connect()


ANA, REV = {"name": "Ana", "role": "analyst"}, {"name": "Rex", "role": "reviewer"}


# 1 source inventory -------------------------------------------------------------
def test_inventory_listed_with_metadata(con):
    rows = con.execute("SELECT d.*, (SELECT COUNT(*) FROM passages p WHERE p.doc_id=d.id) n FROM documents d").fetchall()
    assert len(rows) >= 10
    for r in rows:
        assert r["family"] and r["version_label"] and r["sha256"] and len(r["sha256"]) == 64 and r["n"] > 0
    html = client("Ana", "analyst").get("/sources").text
    assert "Advance Notice" in html and "superseded" in html


# 2 versioning ---------------------------------------------------------------------
def test_advance_notice_superseded_by_final(con):
    adv = con.execute("SELECT * FROM documents WHERE series='rate-notice-py2027' AND version_label='Advance Notice'").fetchone()
    fin = con.execute("SELECT * FROM documents WHERE series='rate-notice-py2027' AND version_label='Rate Announcement'").fetchone()
    assert adv["superseded_by"] == fin["id"] and fin["superseded_by"] is None


def test_changed_content_creates_new_version_and_keeps_old(con):
    old = con.execute("SELECT * FROM documents WHERE series='hpms-frailty-2026'").fetchone()
    import pymupdf
    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), "Revised frailty memo text for version test, effective January 1, 2026.")
    item = dict(series=old["series"], family=old["family"], payment_year=old["payment_year"], title=old["title"],
                version_label=old["version_label"], issued_status=old["issued_status"], source_url=old["source_url"],
                published_date="2026-06-20")
    blob = pdf.tobytes()
    new_id, action = ingest.ingest_bytes(con, item, blob)
    assert action == "new_version"
    rows = con.execute("SELECT * FROM documents WHERE series='hpms-frailty-2026' ORDER BY version_no").fetchall()
    assert [r["version_no"] for r in rows] == [1, 2]
    assert rows[0]["superseded_by"] == new_id and rows[1]["superseded_by"] is None
    # same bytes again -> unchanged
    assert ingest.ingest_bytes(con, item, blob)[1] == "unchanged"


# 3 seed coverage + cms.gov only (reject_if) ------------------------------------
def test_three_families_and_cms_only(con):
    fams = {r[0] for r in con.execute("SELECT DISTINCT family FROM documents")}
    assert {"rate_notice", "model_software", "hpms_memo"} <= fams
    for (u,) in con.execute("SELECT source_url FROM documents"):
        assert urlparse(u).hostname in ("www.cms.gov", "cms.gov")


def test_non_cms_source_rejected():
    with pytest.raises(ingest.IngestError):
        ingest.check_source("https://example.com/2027-announcement.pdf")
    with pytest.raises(ingest.IngestError):
        ingest.check_source("http://www.cms.gov/files/document/x.pdf")  # https only


# 4 search with citations ---------------------------------------------------------
def test_search_ranks_py2027_announcement_with_page_links(con):
    from app.search import search
    res = search(con, Q)
    assert res, "no results"
    top = res[:3]
    assert any("CY 2027" in r["title"] and r["version_label"] == "Rate Announcement" for r in top)
    for r in res:
        assert r["loc"] and r["version_label"] and r["effective_date"] is not None
    html = client("Ana", "analyst").get("/", params={"q": Q}).text
    assert "#page=" in html and "Open PDF at p." in html


def test_citation_page_contains_passage_text(con):
    """reject_if: a citation points to a page that does not contain the quoted text."""
    import pymupdf
    from app.search import search
    for r in search(con, Q, limit=10):
        if r["file_type"] != "pdf":
            continue
        doc = con.execute("SELECT local_path FROM documents WHERE id=?", (r["doc_id"],)).fetchone()
        text = con.execute("SELECT text FROM passages WHERE id=?", (r["passage_id"],)).fetchone()[0]
        with pymupdf.open(doc[0]) as d:
            raw = d[r["page"] - 1].get_text("blocks")
            page_text = extract.norm(" ".join(b[4].replace("-\n", "-") for b in raw))
        assert text[:120] in page_text


# 5 filters ---------------------------------------------------------------------------
def test_superseded_filter(con):
    from app.search import search
    default = search(con, "normalization factor", payment_year=2027, family="rate_notice", limit=50)
    assert default and all(r["status"] != "superseded" for r in default)
    allv = search(con, "normalization factor", payment_year=2027, family="rate_notice", include_superseded=True, limit=50)
    assert any(r["status"] == "superseded" and r["version_label"] == "Advance Notice" for r in allv)


# 6 extractive draft ------------------------------------------------------------------
def _draft(con):
    from app.search import search
    pids = [r["passage_id"] for r in search(con, Q)[:3]]
    return workflow.create_draft(con, ANA, Q, pids)


def test_draft_is_verbatim_and_editable(con):
    fid = _draft(con)
    cits = workflow.citations(con, fid)
    assert cits
    for c in cits:
        assert c["quote"] in c["passage_text"]  # reject_if: text not quoted from a source
    c0 = cits[0]
    with pytest.raises(workflow.WorkflowError):
        workflow.update(con, ANA, fid, {}, [(c0["id"], c0["quote"] + " and CMS also said something else")])
    trimmed = c0["quote"][: max(20, len(c0["quote"]) // 2)]
    workflow.update(con, ANA, fid, {"title": "Edited", "effective_date": "January 1, 2027",
                                    "requirement_text": "Apply PY2027 normalization factor."}, [(c0["id"], trimmed)])
    f = workflow.get(con, fid)
    assert f["title"] == "Edited" and f["requirement_text"]


# 7 two-step approval, 8 audit, 9 metrics, 10 export --------------------------------
def test_full_lifecycle_metrics_and_export(con):
    fid = _draft(con)
    workflow.update(con, ANA, fid, {"requirement_text": "Update RAF normalization to PY2027 factor.",
                                    "impact_area": "RA model / RAF calculation"}, [])
    # unapproved never exported
    data, n_before = __import__("app.export", fromlist=["build"]).build(con)
    workflow.submit(con, ANA, fid)
    cits = workflow.citations(con, fid)
    marks = {c["id"]: True for c in cits}
    with pytest.raises(workflow.WorkflowError):  # analyst cannot decide
        workflow.decide(con, ANA, fid, "approved", marks, False, "", "")
    with pytest.raises(workflow.WorkflowError):  # self-review blocked
        workflow.decide(con, {"name": "ana", "role": "reviewer"}, fid, "approved", marks, False, "", "")
    with pytest.raises(workflow.WorkflowError):  # reject needs reason
        workflow.decide(con, REV, fid, "rejected", marks, False, "", "")
    bad = dict(marks)
    bad[cits[0]["id"]] = False
    workflow.decide(con, REV, fid, "rejected", bad, True, "Missing RxHCC factor", "First citation is context, not the factor.")
    assert workflow.get(con, fid)["status"] == "rejected"
    export_mod = __import__("app.export", fromlist=["build"])
    assert export_mod.build(con)[1] == n_before  # rejected not exported
    workflow.submit(con, ANA, fid)
    assert workflow.get(con, fid)["rework_count"] == 1
    workflow.decide(con, REV, fid, "approved", {c["id"]: True for c in workflow.citations(con, fid)}, False, "", "")
    f = workflow.get(con, fid)
    assert f["status"] == "approved" and f["reviewer"] == "Rex"

    acts = [r["action"] for r in con.execute("SELECT action FROM audit WHERE finding_id=? ORDER BY id", (fid,))]
    assert acts[0] == "draft_created" and "submitted" in acts and "rejected" in acts and "resubmitted" in acts and acts[-1] == "approved"
    for r in con.execute("SELECT * FROM audit WHERE finding_id=?", (fid,)):
        assert r["user"] and r["role"] and r["at"]

    from app.metrics import compute
    m = compute(con)
    assert m["rework_total"] >= 1 and m["median_hours_to_approval"] is not None
    assert m["citation_accuracy"] is not None and m["citation_accuracy"] < 1 and m["omission_decisions"] >= 1

    resp = client("Rex", "reviewer").get("/export.xlsx")
    assert resp.status_code == 200
    wb = load_workbook(io.BytesIO(resp.content))
    ws = wb["Work items"]
    headers = [c.value for c in ws[1]]
    for h in ("Work item ID", "Title", "Requirement (approved interpretation)", "Effective date", "Applicability",
              "Citations", "Approver", "Approved (UTC)"):
        assert h in headers
    ids = [r[0] for r in ws.iter_rows(min_row=2, values_only=True)]
    assert f"RI-{fid:04d}" in ids
    approved = {f"RI-{r[0]:04d}" for r in con.execute("SELECT id FROM findings WHERE status='approved'")}
    assert set(ids) == approved  # reject_if: unapproved finding in export


def test_web_flow_end_to_end():
    ana, rex = client("Wendy", "analyst"), client("Carl", "reviewer")
    html = ana.get("/", params={"q": Q}).text
    import re
    pids = re.findall(r'name="pid" value="(\d+)"', html)[:2]
    r = ana.post("/findings", data={"q": Q, "pid": pids}, follow_redirects=False)
    fid = int(r.headers["location"].split("/findings/")[1].split("?")[0])
    page = ana.get(f"/findings/{fid}").text
    assert "quote verified in source" in page
    r = ana.post(f"/findings/{fid}/edit", data={"requirement_text": "Req", "effective_date": "January 1, 2027",
                                                "then_submit": "1"}, follow_redirects=False)
    assert "Submitted" in r.headers["location"]
    page = rex.get(f"/findings/{fid}").text
    cids = re.findall(r'name="cit_(\d+)"', page)
    r = rex.post(f"/findings/{fid}/decide", data={"decision": "rejected", **{f"cit_{c}": "1" for c in set(cids)}},
                 follow_redirects=False)
    assert "err=" in r.headers["location"]  # no reason
    r = rex.post(f"/findings/{fid}/decide", data={"decision": "approved", **{f"cit_{c}": "1" for c in set(cids)}},
                 follow_redirects=False)
    assert "approved" in r.headers["location"]
    assert "Rework cycles" in rex.get("/metrics").text


# HTML ingest ----------------------------------------------------------------------
PAGE = """<!DOCTYPE html><html><head><title>t</title><script>var tok='SCRIPT_TOKEN';</script></head><body>
<header>SITE HEADER</header><nav>NAV MENU</nav>
<main><h1>Risk Adjustment Test Page</h1>
<p>Medicare Advantage organizations must submit encounter data by January 31, 2027 for the final reconciliation.
<p>An unclosed paragraph describing RAPS and the CMS-HCC V28 model for PACE organizations in detail.
<div hidden>HIDDEN COPY</div><h2>ESRD</h2><ul><li>The ESRD model software applies to dialysis enrollees only.</li></ul>
<div>Page Last Modified: 3/5/2026 10:00 AM</div></main>
<footer>FOOTER TEXT</footer></body></html>"""


def test_html_extraction_skips_chrome_and_keeps_sections():
    chunks, last_mod = extract.html_passages(PAGE.encode())
    text = " ".join(t for _, _, t in chunks)
    for junk in ("SCRIPT_TOKEN", "SITE HEADER", "NAV MENU", "HIDDEN COPY", "FOOTER TEXT"):
        assert junk not in text
    assert "submit encounter data by January 31, 2027" in text and "unclosed paragraph" in text
    assert [loc for _, loc, _ in chunks][0].startswith("sec. 1: Risk Adjustment Test Page")
    assert any(loc.startswith("sec. 2: ESRD") for _, loc, _ in chunks)
    assert last_mod == "2026-03-05"
    assert extract.sniff_type(PAGE.encode(), "page") == "html"
    with pytest.raises(ValueError):
        extract.sniff_type(b"\x00\x01binary", "x.bin")


def test_html_ingest_versions_on_content_not_template(con):
    item = dict(series="web-test-page", family="hpms_memo", title="Test HTML page", version_label="Web page",
                issued_status="final", source_url="https://www.cms.gov/test-page")
    doc_id, action = ingest.ingest_bytes(con, item, PAGE.encode())
    d = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    assert action == "new" and d["file_type"] == "html" and d["published_date"] == "2026-03-05"
    # template / nav / script change only -> unchanged
    retemplated = PAGE.replace("NAV MENU", "NEW NAV").replace("SCRIPT_TOKEN", "OTHER_TOKEN")
    assert ingest.ingest_bytes(con, item, retemplated.encode())[1] == "unchanged"
    # content change -> new version, old superseded
    edited = PAGE.replace("January 31, 2027", "February 28, 2027").replace("3/5/2026", "4/1/2026")
    new_id, action = ingest.ingest_bytes(con, item, edited.encode())
    assert action == "new_version"
    assert con.execute("SELECT superseded_by FROM documents WHERE id=?", (doc_id,)).fetchone()[0] == new_id
    # searchable, quotable, served sandboxed
    from app.search import search
    hits = [r for r in search(con, "submit encounter data February 2027") if r["doc_id"] == new_id]
    assert hits and hits[0]["loc"].startswith("sec. 1")
    fid = workflow.create_draft(con, ANA, "encounter data deadline", [hits[0]["passage_id"]])
    assert all(c["quote"] in c["passage_text"] for c in workflow.citations(con, fid))
    r = client("Ana", "analyst").get(f"/files/{new_id}")
    assert r.status_code == 200 and r.headers["content-security-policy"] == "sandbox"


def test_seeded_cms_html_page(con):
    d = con.execute("SELECT * FROM documents WHERE file_type='html' AND series='web-risk-adjustment'").fetchone()
    assert d and urlparse(d["source_url"]).hostname == "www.cms.gov" and d["published_date"]
    assert con.execute("SELECT COUNT(*) FROM passages WHERE doc_id=?", (d["id"],)).fetchone()[0] > 0


# Embedding search -------------------------------------------------------------------
from app import embed  # noqa: E402

needs_model = pytest.mark.skipif(not embed.status()["available"], reason="embedding model unavailable")


@needs_model
def test_paraphrased_questions(con):
    from tests.eval_paraphrase import run
    _, ranks, summary = run(con)
    assert summary["hybrid"]["hit@5"] >= 9 and summary["hybrid"]["hit@10"] == 10, ranks
    _, ranks, held = run(con, which="heldout")
    assert held["hybrid"]["hit@10"] >= 7, ranks  # questions never used to tune the glossary or weights


@needs_model
def test_glossary_fixes_coding_pattern_and_frailty(con):
    from app.search import search
    coding = search(con, "How much are 2027 risk scores cut to offset more thorough diagnosis documentation by "
                         "private plans compared with traditional Medicare?")[:5]
    assert any("coding pattern adjustment factor of 5.9" in con.execute(
        "SELECT text FROM passages WHERE id=?", (r["passage_id"],)).fetchone()[0] for r in coding)
    frail = search(con, "Which plans get an extra payment based on how impaired their enrollees are in everyday activities?")[:3]
    assert any("frailty" in r["title"].lower() or "frailty adjustment" in con.execute(
        "SELECT text FROM passages WHERE id=?", (r["passage_id"],)).fetchone()[0].lower() for r in frail)


def test_glossary_is_shown_and_does_not_fire_on_plain_cms_queries():
    from app import glossary
    assert glossary.expand(Q) == [] and glossary.expand("2027 Rate Announcement effective date") == []
    e = glossary.expand("members who need help with bathing")
    assert [x["term"] for x in e] == ["frailty adjustment"] and e[0]["trigger"]
    html = client("Ana", "analyst").get("/", params={"q": "members who need help with bathing", "mode": "keyword"}).text
    assert "Also searched CMS terms" in html and "frailty adjustment" in html


@needs_model
def test_semantic_mode_respects_filters(con):
    from app.search import search
    res = search(con, "money paid in error", family="hpms_memo", mode="semantic")
    assert res and all(r["family"] == "hpms_memo" and r["status"] != "superseded" for r in res)
    assert all(r["match"] == "semantic" and r["similarity"] is not None for r in res)
    assert all(r["snippet"] for r in res)


@needs_model
def test_paraphrased_draft_quotes_are_relevant_and_verbatim(con):
    from app.search import search
    q = "Do diagnoses from phone-only visits still count toward payment?"
    top = search(con, q)[:2]
    fid = workflow.create_draft(con, ANA, q, [r["passage_id"] for r in top])
    cits = workflow.citations(con, fid)
    assert all(c["quote"] in c["passage_text"] for c in cits)
    assert any("audio-only" in c["quote"] for c in cits)


@needs_model
def test_new_documents_are_embedded_on_ingest(con):
    d = con.execute("SELECT id FROM documents WHERE series='web-test-page' ORDER BY id DESC LIMIT 1").fetchone()
    if d is None:
        pytest.skip("HTML ingest test did not run first")
    n_pass = con.execute("SELECT COUNT(*) FROM passages WHERE doc_id=?", (d[0],)).fetchone()[0]
    n_emb = con.execute("SELECT COUNT(*) FROM embeddings e JOIN passages p ON p.id=e.passage_id WHERE p.doc_id=?",
                        (d[0],)).fetchone()[0]
    assert n_pass and n_emb == n_pass


def test_falls_back_to_keyword_without_model(con, monkeypatch):
    from app import search as s
    monkeypatch.setattr(s.embed, "status", lambda: {"available": False, "model": "x", "error": "offline"})
    res = s.search(con, Q, mode="hybrid")
    assert res and all(r["match"] == "keyword" and r["mode"] == "keyword" for r in res)


def test_runs_without_numpy():
    """Ingest, keyword search and the workflow must work where NumPy is missing or blocked (e.g. Application Control)."""
    import subprocess
    import sys
    code = (
        "import sys; sys.modules['numpy'] = None\n"  # any 'import numpy' now raises ImportError
        "from app import ingest, workflow, export, metrics\n"
        "from app.db import connect\n"
        "from app import embed\n"
        "from app.search import search\n"
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "con = connect()\n"
        "st = embed.status(); assert not st['available'] and 'numpy' in st['error'], st\n"
        "res = search(con, 'normalization factor PY2027')\n"
        "assert res and all(r['match'] == 'keyword' for r in res)\n"
        "fid = workflow.create_draft(con, {'name': 'Ana', 'role': 'analyst'}, 'normalization factor', [res[0]['passage_id']])\n"
        "assert workflow.citations(con, fid)\n"
        "c = TestClient(app); c.post('/login', data={'name': 'Ana', 'role': 'analyst'})\n"
        "html = c.get('/', params={'q': 'normalization factor'}).text\n"
        "assert 'Meaning-based search is off' in html\n"
        "print('ok')\n"
    )
    env = dict(os.environ, CRIA_DATA=TMP)
    r = subprocess.run([sys.executable, "-W", "ignore", "-c", code], cwd=os.path.dirname(SRC), env=env,
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stderr[-2000:]


# expanded sources (earlier years, all model software, RA memos, manuals and RADV) ---------
def test_expanded_source_families(con):
    fams = {r[0] for r in con.execute("SELECT DISTINCT family FROM documents")}
    assert "manual_radv" in fams
    years = {r[0] for r in con.execute("SELECT DISTINCT payment_year FROM documents WHERE family='rate_notice'")}
    assert {2023, 2024, 2025, 2026, 2027} <= years
    assert con.execute("SELECT COUNT(*) FROM documents WHERE family='hpms_memo'").fetchone()[0] >= 40


def test_legacy_word_doc_is_extracted(con):
    r = con.execute("""SELECT d.*, (SELECT COUNT(*) FROM passages p WHERE p.doc_id=d.id) n FROM documents d
                       WHERE file_type='doc' AND title LIKE 'ESRD V24 model software%' LIMIT 1""").fetchone()
    assert r and r["n"] > 0
    text = " ".join(extract.doc_paragraphs(r["local_path"]))
    assert "ESRD" in text and "SAS" in text and "\x13" not in text
    assert client("Ana", "analyst").get(f"/files/{r['id']}").headers["content-type"] == "application/msword"


def test_midyear_software_supersedes_initial_and_2023_radv_rule_supersedes_ffs_adjuster(con):
    ini = con.execute("SELECT * FROM documents WHERE series='model-software-cms-hcc-v28-py2026' AND version_label LIKE 'Initial%'").fetchone()
    mid = con.execute("SELECT * FROM documents WHERE series='model-software-cms-hcc-v28-py2026' AND version_label LIKE 'Midyear%'").fetchone()
    assert ini["superseded_by"] == mid["id"] and mid["superseded_by"] is None
    rows = con.execute("SELECT * FROM documents WHERE series='radv-payment-error-methodology' ORDER BY published_date").fetchall()
    assert rows[-1]["version_label"] == "2023 final rule fact sheet" and rows[-1]["superseded_by"] is None
    assert all(r["superseded_by"] == rows[-1]["id"] for r in rows[:-1])


def test_unchanged_reingest_refreshes_metadata(con):
    d = con.execute("SELECT * FROM documents WHERE series='radv-checklist'").fetchone()
    item = dict(series=d["series"], family=d["family"], payment_year=None, title=d["title"] + " (renamed)",
                version_label=d["version_label"], issued_status=d["issued_status"], source_url=d["source_url"],
                published_date="2020-01-01")
    raw = open(d["local_path"], "rb").read()
    assert ingest.ingest_bytes(con, item, raw) == (d["id"], "unchanged")
    r = con.execute("SELECT * FROM documents WHERE id=?", (d["id"],)).fetchone()
    assert r["title"].endswith("(renamed)") and r["published_date"] == "2020-01-01"
