"""Rule-based extraction: text chunking, sentences, effective dates, applicability tags.

Everything here is deterministic and transparent; analysts can edit every extracted value.
"""
import re

WS = re.compile(r"\s+")


def norm(s):
    """Whitespace-normalise; stored passage text and quotes both use this form."""
    return WS.sub(" ", (s or "").replace("­", "")).strip()


# ---------------------------------------------------------------- chunking
def chunk_blocks(blocks, max_chars=1400):
    """Group consecutive text blocks into chunks of at most ~max_chars."""
    out, cur = [], ""
    for b in blocks:
        b = norm(b)
        if not b:
            continue
        if cur and len(cur) + len(b) + 1 > max_chars:
            out.append(cur)
            cur = b
        else:
            cur = f"{cur} {b}".strip()
    if cur:
        out.append(cur)
    return out


def pdf_passages(path):
    """Yield (page, loc, text) for each chunk of each PDF page."""
    import pymupdf

    with pymupdf.open(path) as doc:
        n = doc.page_count
        for i, page in enumerate(doc, start=1):
            blocks = [re.sub(r"(?<=\w)-\n(?=\w)", "-", b[4]) for b in page.get_text("blocks") if b[6] == 0]
            for text in chunk_blocks(blocks):
                if len(text) >= 40:
                    yield i, f"p. {i}", text
    return n


def pdf_page_count(path):
    import pymupdf

    with pymupdf.open(path) as doc:
        return doc.page_count


def docx_passages(path):
    """Yield (None, 'para a-b', text) chunks; .docx has no stable page numbers."""
    import docx

    d = docx.Document(path)
    paras = [p.text for p in d.paragraphs]
    for t in d.tables:
        for r in t.rows:
            paras.append(" | ".join(c.text for c in r.cells))
    cur, start = "", 1
    for i, p in enumerate(paras, start=1):
        p = norm(p)
        if not p:
            continue
        if cur and len(cur) + len(p) + 1 > 1400:
            yield None, f"para {start}-{i - 1}", cur
            cur, start = p, i
        else:
            if not cur:
                start = i
            cur = f"{cur} {p}".strip()
    if cur:
        yield None, f"para {start}-{len(paras)}", cur


# ---------------------------------------------------------------- sentences
_SENT = re.compile(r"(?<=[.;:!?])\s+(?=[A-Z(\"“•])")


def sentences(text):
    return [s.strip() for s in _SENT.split(text) if len(s.strip()) > 20]


STOP = set("""a an and are as at be by for from has have in is it its of on or that the this to was were will with what
which when how does do did should can may their there these those than then also into not no about under over per""".split())


def terms(q):
    return [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-\.]*", (q or "").lower()) if t not in STOP and len(t) > 1]


def best_sentences(text, query, k=2, max_len=420):
    qt = set(terms(query))
    scored = []
    for i, s in enumerate(sentences(text)):
        st = set(terms(s))
        score = len(qt & st) + 0.5 * sum(1 for t in qt if t in s.lower())
        if len(s) > max_len:
            s = s[:max_len].rsplit(" ", 1)[0]
        scored.append((score, -i, s))
    scored.sort(reverse=True)
    picked = [s for sc, _, s in scored[:k] if sc > 0] or [s for _, _, s in scored[:1]]
    # keep document order
    return sorted(picked, key=lambda s: text.find(s))


# ---------------------------------------------------------------- dates
MONTHS = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
DATE = re.compile(rf"\b{MONTHS}\s+\d{{1,2}},\s+\d{{4}}\b")
EFFECTIVE_CUES = re.compile(r"effective|beginning|begin|starting|start|apply|applies|implement|for (?:CY|PY|payment year)", re.I)
DEADLINE_CUES = re.compile(r"deadline|due|no later than|by close of business|must (?:be )?submit", re.I)


def key_dates(text):
    """Return [(date, kind, sentence)] where kind is 'effective' | 'deadline' | 'date'."""
    out = []
    for s in sentences(text) or [text]:
        for d in DATE.findall(s):
            kind = "deadline" if DEADLINE_CUES.search(s) else "effective" if EFFECTIVE_CUES.search(s) else "date"
            out.append((d, kind, s))
    return out


def effective_date(text, payment_year):
    """Best-guess effective date with its basis. Always shown as a suggestion to verify."""
    dates = key_dates(text)
    for want in ("effective", "deadline"):
        for d, kind, s in dates:
            if kind == want:
                return d, f"{kind} cue in source text"
    if payment_year:
        return f"January 1, {payment_year}", f"inferred from payment year {payment_year} - verify"
    if dates:
        return dates[0][0], "first date in passage - verify"
    return "", "no date found"


# ---------------------------------------------------------------- applicability
TAGS = [
    ("MA / CMS-HCC", r"\bCMS-HCC\b|Medicare Advantage|\bMA organi[sz]ations?\b"),
    ("PACE", r"\bPACE\b|Programs? of All-Inclusive Care"),
    ("ESRD", r"\bESRD\b|dialysis|kidney transplant"),
    ("Part D / RxHCC", r"RxHCC|\bPart D\b"),
    ("D-SNP / FIDE", r"D-SNPs?\b|\bFIDE\b|\bHIDE\b|dual eligible special needs|\bAIP\b"),
    ("V28 model", r"\bV28\b|2024 CMS-HCC model"),
    ("V24 model", r"\bV24\b|2020 CMS-HCC model"),
    ("Encounter data / RAPS", r"encounter data|\bEDS\b|\bEDPS\b|\bRAPS\b"),
    ("Normalization", r"normali[sz]ation"),
    ("Coding pattern adj.", r"coding pattern|MA coding"),
    ("Frailty", r"frailty"),
    ("Overpayment / RADV", r"overpayment|\bRADV\b"),
    ("Sweep / reconciliation", r"\bsweep\b|final reconciliation|midyear|mid-year"),
    ("Model software / mappings", r"ICD-10.{0,20}mapping|model software|\bSAS\b|python software"),
]


def applicability(text, family=None):
    tags = [name for name, rx in TAGS if re.search(rx, text, re.I)]
    if family == "model_software" and "Model software / mappings" not in tags:
        tags.append("Model software / mappings")
    return tags
