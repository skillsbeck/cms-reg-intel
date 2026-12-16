"""Web app: ask / search -> draft finding -> two-step approval -> Excel work items.

Run:  uvicorn app.main:app --port 8000
"""
import os
import re
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from . import answer, embed, export, glossary, ingest, metrics, search, workflow
from .db import connect, effective_status

HERE = os.path.dirname(__file__)
app = FastAPI(title="CMS Regulatory Intelligence Assistant")
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(HERE, "templates"))

FAMILY_LABELS = {"rate_notice": "Advance/Rate Notice", "model_software": "HCC model software", "hpms_memo": "HPMS / RA memo",
                 "manual_radv": "Manual / RADV guidance"}
IMPACT_AREAS = ["RA model / RAF calculation", "Diagnosis mapping / filtering", "Encounter data / RAPS submission",
                "Payment reconciliation / sweeps", "Overpayment / RADV", "Reporting / analytics", "No action needed"]


def highlight(text, hl=None):
    t = str(escape(text))
    t = t.replace("[[", "<mark>").replace("]]", "</mark>")
    if hl:
        h = str(escape(hl))
        t = t.replace(h, f"<mark>{h}</mark>")
    return Markup(t)


def answer_html(segments):
    """Chat answer -> HTML: escaped text, **bold**, line breaks, and [n] links to the cited passage span."""
    out = []
    for seg in segments:
        t = str(escape(seg["text"]))
        t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t).replace("\n", "<br>")
        seen = set()
        for c in seg["cites"]:
            if c["n"] in seen:
                continue
            seen.add(c["n"])
            href = f"/passage/{c['pid']}?hl={quote_plus(c['quote'])}"
            t += f'<sup class="cn"><a href="{href}" title="{escape(c["quote"])}">[{c["n"]}]</a></sup>'
        out.append(t)
    return Markup("".join(out))


tpl.env.filters["hl"] = highlight
tpl.env.filters["answer_html"] = answer_html
tpl.env.globals.update(FAMILY_LABELS=FAMILY_LABELS, IMPACT_AREAS=IMPACT_AREAS, quote_plus=quote_plus)


def db():
    return connect()


def current_user(request):
    v = request.cookies.get("cria_user", "")
    if "|" not in v:
        return None
    name, role = v.rsplit("|", 1)
    return {"name": name, "role": role} if role in ("analyst", "reviewer") and name else None


def render(request, name, **ctx):
    ctx.update(request=request, user=current_user(request), err=request.query_params.get("err"),
               msg=request.query_params.get("msg"))
    return tpl.TemplateResponse(request, name, ctx)


def back(url, err=None, msg=None):
    sep = "&" if "?" in url else "?"
    if err:
        url += f"{sep}err={quote_plus(str(err))}"
    elif msg:
        url += f"{sep}msg={quote_plus(msg)}"
    return RedirectResponse(url, status_code=303)


@app.middleware("http")
async def require_login(request: Request, call_next):
    open_paths = ("/login", "/static")
    if not request.url.path.startswith(open_paths) and not current_user(request):
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)


# ------------------------------------------------------------------ auth
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html")


@app.post("/login")
def login(name: str = Form(...), role: str = Form(...)):
    name = name.strip().replace("|", "")
    if not name or role not in ("analyst", "reviewer"):
        return back("/login", "Enter a name and pick a role.")
    r = RedirectResponse("/" if role == "analyst" else "/findings?status=submitted", status_code=303)
    r.set_cookie("cria_user", f"{name}|{role}", httponly=True, samesite="lax")
    return r


@app.get("/logout")
def logout():
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie("cria_user")
    return r


# ------------------------------------------------------------------ search
@app.get("/", response_class=HTMLResponse)
def home(request: Request, q: str = "", py: str = "", family: str = "", sup: str = "", mode: str = "hybrid"):
    con = db()
    mode = mode if mode in search.MODES else "hybrid"
    results = search.search(con, q, py or None, family or None, include_superseded=bool(sup), mode=mode) if q else []
    years = [r[0] for r in con.execute("SELECT DISTINCT payment_year FROM documents WHERE payment_year IS NOT NULL ORDER BY 1 DESC")]
    return render(request, "search.html", q=q, py=py, family=family, sup=sup, results=results, years=years,
                  mode=mode, sem=embed.status(), expansions=glossary.expand(q) if q else [],
                  qyears=search.years_in(q) if q and not py else [])


# ------------------------------------------------------------------ chat answers
def _chat(con, cid):
    return con.execute("SELECT * FROM chats WHERE id=?", (cid,)).fetchone()


@app.get("/chat", response_class=HTMLResponse)
def chat_home(request: Request, q: str = "", py: str = "", family: str = "", sup: str = ""):
    con = db()
    chats = con.execute("""SELECT c.*, (SELECT COUNT(*) FROM chat_turns t WHERE t.chat_id=c.id) AS n
                           FROM chats c WHERE user=? ORDER BY id DESC LIMIT 50""", (current_user(request)["name"],)).fetchall()
    years = [r[0] for r in con.execute("SELECT DISTINCT payment_year FROM documents WHERE payment_year IS NOT NULL ORDER BY 1 DESC")]
    return render(request, "chat_home.html", chats=chats, years=years, q=q, py=py, family=family, sup=sup, ans=answer.status())


@app.post("/chat")
def chat_new(request: Request, q: str = Form(""), py: str = Form(""), family: str = Form(""), sup: str = Form("")):
    con = db()
    user = current_user(request)
    if not q.strip():
        return back("/chat", "Type a question.")
    cid = answer.new_chat(con, user, q, int(py) if py else None, family or None, bool(sup))
    try:
        tid = answer.ask(con, user, cid, q, [], int(py) if py else None, family or None, bool(sup))
    except answer.AnswerError as e:
        return back(f"/chat/{cid}", e)
    return RedirectResponse(f"/chat/{cid}#t{tid}", status_code=303)


@app.get("/chat/{cid}", response_class=HTMLResponse)
def chat_show(request: Request, cid: int):
    con = db()
    c = _chat(con, cid)
    if not c:
        return back("/chat", "Conversation not found.")
    return render(request, "chat.html", c=c, turns=answer.turns(con, cid), ans=answer.status())


@app.post("/chat/{cid}")
def chat_followup(request: Request, cid: int, q: str = Form("")):
    con = db()
    c = _chat(con, cid)
    if not c:
        return back("/chat", "Conversation not found.")
    try:
        tid = answer.ask(con, current_user(request), cid, q, answer.turns(con, cid),
                         c["payment_year"], c["family"], bool(c["include_superseded"]))
    except answer.AnswerError as e:
        return back(f"/chat/{cid}", e)
    return RedirectResponse(f"/chat/{cid}#t{tid}", status_code=303)


@app.post("/chat/{cid}/turns/{tid}/finding")
def chat_to_finding(request: Request, cid: int, tid: int):
    con = db()
    user = current_user(request)
    if user["role"] != "analyst":
        return back(f"/chat/{cid}", "Only analysts draft findings.")
    turn = next((t for t in answer.turns(con, cid) if t["id"] == tid), None)
    if not turn:
        return back(f"/chat/{cid}", "Answer not found.")
    try:
        fid = workflow.create_draft_from_answer(con, user, cid, turn, _chat(con, cid)["title"])
    except workflow.WorkflowError as e:
        return back(f"/chat/{cid}#t{tid}", e)
    return back(f"/findings/{fid}", msg="Draft created from the chat answer. The evidence is the cited quotes; the "
                "Requirement holds the AI answer, marked AI-drafted. Check and edit both before submitting.")


# ------------------------------------------------------------------ findings
@app.post("/findings")
async def new_finding(request: Request):
    form = await request.form()
    user = current_user(request)
    if user["role"] != "analyst":
        return back("/", "Only analysts draft findings.")
    ids = form.getlist("pid")
    try:
        fid = workflow.create_draft(db(), user, form.get("q", ""), ids)
    except workflow.WorkflowError as e:
        return back(f"/?q={quote_plus(form.get('q', ''))}", e)
    return back(f"/findings/{fid}", msg="Draft created from selected passages. Verify every field before submitting.")


@app.get("/findings", response_class=HTMLResponse)
def list_findings(request: Request, status: str = ""):
    con = db()
    sql = "SELECT f.*, (SELECT COUNT(*) FROM citations c WHERE c.finding_id=f.id) AS n_cit FROM findings f"
    rows = con.execute(sql + (" WHERE status=?" if status else "") + " ORDER BY f.id DESC",
                       (status,) if status else ()).fetchall()
    return render(request, "findings.html", rows=rows, status=status)


@app.get("/findings/{fid}", response_class=HTMLResponse)
def show_finding(request: Request, fid: int):
    con = db()
    try:
        f = workflow.get(con, fid)
    except workflow.WorkflowError:
        return back("/findings", "Finding not found.")
    cits = workflow.citations(con, fid)
    hist = con.execute("SELECT * FROM audit WHERE finding_id=? ORDER BY id", (fid,)).fetchall()
    return render(request, "finding.html", f=f, cits=cits, hist=hist)


@app.post("/findings/{fid}/edit")
async def edit_finding(request: Request, fid: int):
    form = await request.form()
    fields = {k: form.get(k, "") for k in workflow.FIELDS if k in form}
    quotes = []
    for k in form.keys():
        if k.startswith("quote_"):
            cid = int(k[6:])
            quotes.append((cid, None if form.get(f"remove_{cid}") else form.get(k)))
    try:
        workflow.update(db(), current_user(request), fid, fields, quotes)
        if form.get("new_passage_id") and form.get("new_quote"):
            workflow.add_citation(db(), current_user(request), fid, form["new_passage_id"], form["new_quote"])
    except (workflow.WorkflowError, ValueError) as e:
        return back(f"/findings/{fid}", e)
    if form.get("then_submit"):
        return submit_finding(request, fid)
    return back(f"/findings/{fid}", msg="Saved.")


@app.post("/findings/{fid}/submit")
def submit_finding(request: Request, fid: int):
    try:
        workflow.submit(db(), current_user(request), fid)
    except workflow.WorkflowError as e:
        return back(f"/findings/{fid}", e)
    return back(f"/findings/{fid}", msg="Submitted to compliance review.")


@app.post("/findings/{fid}/decide")
async def decide_finding(request: Request, fid: int):
    form = await request.form()
    marks = {}
    for k in form.keys():
        if k.startswith("cit_"):
            marks[int(k[4:])] = form.get(k) == "1"
    try:
        workflow.decide(db(), current_user(request), fid, form.get("decision", ""), marks,
                        form.get("omission") == "1", form.get("omission_note", ""), form.get("reason", ""))
    except workflow.WorkflowError as e:
        return back(f"/findings/{fid}", e)
    return back(f"/findings/{fid}", msg=f"Finding {form.get('decision')}.")


# ------------------------------------------------------------------ sources & evidence
@app.get("/sources", response_class=HTMLResponse)
def sources(request: Request):
    con = db()
    rows = con.execute("""SELECT d.*, (SELECT COUNT(*) FROM passages p WHERE p.doc_id=d.id) AS n_pass,
                                 s.title AS sup_title FROM documents d LEFT JOIN documents s ON s.id=d.superseded_by
                          ORDER BY d.family, d.series, COALESCE(d.published_date,''), d.version_no""").fetchall()
    return render(request, "sources.html", rows=rows, effective_status=effective_status)


@app.post("/sources")
def add_source(request: Request, source_url: str = Form(...), series: str = Form(...), family: str = Form(...),
               title: str = Form(...), version_label: str = Form(...), issued_status: str = Form(...),
               payment_year: str = Form(""), published_date: str = Form(""), member_path: str = Form("")):
    item = dict(source_url=source_url.strip(), series=series.strip(), family=family, title=title.strip(),
                version_label=version_label.strip(), issued_status=issued_status,
                payment_year=int(payment_year) if payment_year.strip() else None,
                published_date=published_date.strip() or None, member_path=member_path.strip() or None)
    try:
        doc_id, action = ingest.ingest_item(db(), item)
    except Exception as e:
        return back("/sources", e)
    return back("/sources", msg=f"Document #{doc_id}: {action}.")


@app.get("/passage/{pid}", response_class=HTMLResponse)
def show_passage(request: Request, pid: int, hl: str = ""):
    con = db()
    try:
        p = workflow.passage(con, pid)
    except workflow.WorkflowError:
        return back("/", "Passage not found.")
    doc = con.execute("SELECT * FROM documents WHERE id=?", (p["doc_id"],)).fetchone()
    same = con.execute("SELECT * FROM passages WHERE doc_id=? AND loc=? ORDER BY id", (p["doc_id"], p["loc"])).fetchall()
    return render(request, "passage.html", p=p, doc=doc, same=same, hl=hl, status=effective_status(doc))


@app.get("/files/{doc_id}")
def file(doc_id: int):
    d = db().execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not d:
        return Response(status_code=404)
    mt = {"pdf": "application/pdf", "html": "text/html; charset=utf-8",
          "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          "doc": "application/msword"}[d["file_type"]]
    # Cached CMS HTML is shown sandboxed: no scripts, no same-origin access to this app.
    headers = {"Content-Security-Policy": "sandbox"} if d["file_type"] == "html" else None
    return FileResponse(d["local_path"], media_type=mt, content_disposition_type="inline",
                        filename=f"doc{doc_id}.{d['file_type']}", headers=headers)


# ------------------------------------------------------------------ metrics & export
@app.get("/metrics", response_class=HTMLResponse)
def show_metrics(request: Request):
    return render(request, "metrics.html", m=metrics.compute(db()))


@app.get("/export.xlsx")
def export_xlsx():
    data, n = export.build(db())
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="approved_work_items.xlsx"',
                             "X-Work-Items": str(n)})
