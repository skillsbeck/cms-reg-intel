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


def doc_paragraphs(path):
    """Paragraph text of a legacy Word 97-2003 .doc (CMS model software descriptions use them).

    Reads the main-document text through the piece table (MS-DOC spec): FIB -> Clx in the table stream ->
    pieces, each either cp1252 ("compressed") or UTF-16LE. Field codes are dropped, field results kept.
    Pure Python (olefile), so no compiled code for Windows application control to block.
    """
    import struct

    import olefile

    with olefile.OleFileIO(path) as ole:
        wd = ole.openstream("WordDocument").read()
        flags = struct.unpack_from("<H", wd, 0x0A)[0]
        table = ole.openstream("1Table" if flags & 0x0200 else "0Table").read()
    ccp_text = struct.unpack_from("<i", wd, 0x4C)[0]
    fc_clx, lcb_clx = struct.unpack_from("<II", wd, 0x1A2)
    clx, i = table[fc_clx:fc_clx + lcb_clx], 0
    while i < len(clx) and clx[i] == 0x01:  # Prc entries (property modifiers): skip
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i >= len(clx) or clx[i] != 0x02:
        raise ValueError("no piece table in .doc")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + lcb]
    n = (lcb - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    parts = []
    for k in range(n):
        start, end = cps[k], min(cps[k + 1], ccp_text)
        if start >= end:
            continue
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        if fc & 0x40000000:
            off = (fc & ~0x40000000) // 2
            parts.append(wd[off:off + end - start].decode("cp1252", "replace"))
        else:
            parts.append(wd[fc:fc + 2 * (end - start)].decode("utf-16-le", "replace"))
    text = "".join(parts)
    text = re.sub(r"\x13[^\x13\x14\x15]*\x14", "", text)          # field instruction, keep its result
    text = re.sub(r"\x13[^\x13\x14\x15]*\x15", "", text)          # field with no result
    text = text.replace("\x15", "").replace("\x07", " | ").replace("\x0b", " ").replace("\x0c", "\r")
    text = re.sub(r"[\x00-\x08\x0e-\x1f]", "", text)
    return text.split("\r")


def paragraph_chunks(paras):
    """Yield (None, 'para a-b', text) chunks from a list of paragraphs (Word files have no stable pages)."""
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


def doc_passages(path):
    yield from paragraph_chunks(doc_paragraphs(path))


# ---------------------------------------------------------------- html
from html.parser import HTMLParser  # noqa: E402

_SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "form", "button", "template", "iframe"}
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
_BLOCK = {"p", "div", "li", "ul", "ol", "table", "tr", "td", "th", "section", "article", "main", "aside", "dd", "dt",
          "dl", "blockquote", "pre", "figure", "figcaption", "caption", "br", "hr"}
_HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}
LAST_MODIFIED = re.compile(r"Page Last Modified:\s*(\d{1,2})/(\d{1,2})/(\d{4})", re.I)


class _HTMLText(HTMLParser):
    """Collects (heading, [blocks]) sections from page text, skipping scripts and site chrome."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip, self.skip_tag = 0, None
        self.sections = [["", []]]  # [heading, blocks]
        self.buf, self.in_head = [], False

    def _flush(self):
        text = norm("".join(self.buf))
        self.buf = []
        if not text:
            return
        if self.in_head:
            self.sections.append([text, []])
        else:
            self.sections[-1][1].append(text)

    def handle_starttag(self, tag, attrs):
        if self.skip_tag:  # inside a skipped element: only count nesting of the same tag
            if tag == self.skip_tag:
                self.skip += 1
            return
        if tag in _VOID:
            if tag in _BLOCK:
                self._flush()
            return
        if tag in _SKIP or ("hidden", None) in attrs or ("aria-hidden", "true") in attrs:
            self.skip_tag, self.skip = tag, 1
            return
        if tag in _HEAD:
            self._flush()
            self.in_head = True
        elif tag in _BLOCK:
            self._flush()

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip -= 1
                if not self.skip:
                    self.skip_tag = None
            return
        if tag in _HEAD:
            self._flush()
            self.in_head = False
        elif tag in _BLOCK:
            self._flush()

    def handle_data(self, data):
        if not self.skip_tag:
            self.buf.append(data)


def _main_region(html):
    """Prefer the <main> element (CMS pages wrap content in it); fall back to <body>, then the whole page."""
    for rx in (r"(?is)<main\b.*?</main>", r"(?is)<body\b.*?</body>"):
        m = re.search(rx, html)
        if m:
            return m.group(0)
    return html


def html_passages(data):
    """Return ([(None, 'sec. N: heading', text)], last_modified 'YYYY-MM-DD' or None) from HTML bytes."""
    html = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    p = _HTMLText()
    p.feed(_main_region(html))
    p.close()
    p._flush()
    out, n = [], 0
    for heading, blocks in p.sections:
        if heading:
            blocks = [heading] + blocks
        texts = [t for t in chunk_blocks(blocks) if len(t) >= 40]
        if not texts:
            continue
        n += 1
        label = f"sec. {n}" + (f": {heading[:50]}" if heading else "")
        out.extend((None, label, t) for t in texts)
    m = LAST_MODIFIED.search(re.sub(r"<[^>]+>", " ", html))
    last_mod = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else None
    return out, last_mod


def sniff_type(data, name=""):
    """pdf | docx | doc | html, from content first, then the file name."""
    head = data[:2048].lstrip().lower()
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:2] == b"PK" and name.endswith(".docx"):
        return "docx"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" and name.endswith(".doc"):
        return "doc"
    if head.startswith((b"<!doctype html", b"<html")) or b"<html" in head or name.endswith((".html", ".htm")):
        return "html"
    raise ValueError(f"unsupported file type for {name or 'source'} (expected PDF, Word or HTML)")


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
