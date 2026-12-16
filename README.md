# CMS Regulatory Intelligence Assistant (prototype)

Risk Adjustment Analytics and Compliance. A local web app that searches a curated, versioned collection of official
CMS documents and turns cited evidence into compliance-approved work items. The scope and acceptance tests are in
`spec.json`.

## Run
```
pip install -r requirements.txt
python -m app.ingest                 # fetch + index the sources in inventory.json (cms.gov only)
python -m app.embed                  # build search vectors (one-time; new documents are embedded on ingest)
ant auth login                       # or set ANTHROPIC_API_KEY, for chat answers (optional)
python -m uvicorn app.main:app --port 8000   # open http://localhost:8000
python -m pytest -q tests            # acceptance tests (run on a temp copy of the database)
```

## Workflow
0. **Ask** (chat): type a question in your own words and get a written answer with a numbered citation on each
   statement; each number links to the exact span of the passage it relies on. Follow-up questions re-search, using
   the previous question as context. See *Chat answers* below.
1. **Search** (analyst): hybrid search over page-level passages. It combines keyword (BM25) and meaning-based
   (embedding) results, so a question in your own words can still find the passage. You can also pick
   keyword-only or meaning-only. Each result shows whether it matched on keywords, meaning, or both. Filter by payment year, document type and
   status. Superseded versions are hidden by default. Every result shows the document, version, page, a rule-based
   effective date (with how it was derived), and applicability tags.
2. **Draft finding**: pick passages. The evidence summary is built only from verbatim sentences, each with a document,
   version and page citation. Analysts can trim or remove quotes. Any quote that isn't verbatim in its passage is
   rejected. The *Requirement* field holds the analyst's interpretation, kept apart from the quotes.
3. **Compliance review** (reviewer): mark each citation correct or incorrect, flag material omissions, then approve
   or reject. A rejection needs a reason. Reviewers can't decide on findings they drafted, and a finding with an
   incorrect citation or an omission can't be approved.
4. **Export**: `/export.xlsx` holds approved findings only (Work items, Citations and Audit sheets).
5. **Metrics**: median hours from draft to approval, citation accuracy, material-omission rate and rework cycles.

## Chat answers
- Each question runs hybrid search, sends the top 8 passages to Claude (`claude-opus-5-5`, effort `high`) as citable
  documents, and asks it to answer only from them, to say what the passages don't cover, and to give effective
  dates, payment years and applicability where stated. The API's citations feature returns the exact text behind
  each cited statement, so every citation is a verbatim span of a stored passage.
- Earlier turns go in as context text (last 3), not replayed as assistant messages; the documents are always the ones
  retrieved for the current question.
- **Governance**: an answer is a starting point. *Draft finding from this answer* (analysts) builds the evidence
  summary from the cited spans, re-checked as verbatim, and puts the answer into the *Requirement* field under an
  "AI-drafted" note. The finding is badged **AI-assisted**, the export has an *AI-assisted requirement* column, and
  the normal two-step approval applies. Every answer is logged in the audit table with the model and token counts.
- **Credentials**: `ant auth login` (browser sign-in to a Claude Console account) or an `ANTHROPIC_API_KEY`
  environment variable, then restart the app. Without them the Ask page says answers are off; everything else works.
- **What is sent**: the question, up to 3 earlier Q&As, and the retrieved CMS passages (public documents; no PHI).
  Cost is roughly 5–8k input and 0.5–1.5k output tokens per answer (about $0.03–0.06 at Opus 5.5 list prices).
- Settings: `CRIA_ANSWER_MODEL`, `CRIA_ANSWER_EFFORT`, `CRIA_ANSWER_PASSAGES`. If Claude declines a question, the API
  retries it on a fallback model (`fallbacks: "default"`); if that also declines, the page says so.

## Sources and versioning
- `inventory.json` lists 109 cms.gov documents in four families. Replace it with the team's official inventory.
  - **Rate notices**: Advance Notices and Rate Announcements for PY2023–2027.
  - **Model software**: the description document of every CMS-HCC (V22, V24, V28), ESRD (V21, V24) and RxHCC (V05,
    V08) SAS software release for PY2024–2027, initial and midyear/final. Midyear/final supersedes initial for the
    same model and payment year; ordering uses the file dates inside CMS's zips. The ICD-10 mapping spreadsheets are
    not ingested.
  - **HPMS memos**: 48 risk adjustment memos from the HPMS weekly archive, 2024–2026 (implementation memos, data
    submission deadlines, frailty, encounter data, RxHCC, overpayment reporting and payment-year reruns), dated by the
    archive week. Memos covering several payment years have no payment year, so they show under "All years".
  - **Manuals and RADV**: Medicare Managed Care Manual Ch. 7 (Risk Adjustment), PACE Manual Ch. 13 (Payments), the
    RADV program page, the November 2023 contract-level RADV FAQs, the medical record reviewer guidance and checklist,
    and the RADV methodology documents. The 2012 methodology and the 2018 FFS adjuster study are superseded by the
    2023 RADV final rule fact sheet, so they are hidden unless "include superseded" is ticked.
- Downloads are kept in `data/downloads` and reused on later runs; `python -m app.ingest --refresh` downloads again.
  Re-running ingest also applies corrected inventory metadata (titles, dates, status) to unchanged files.
- Supported formats: PDF (cited by page), Word .docx and legacy .doc (cited by paragraph range; .doc is read with
  pure-Python `olefile`) and HTML pages (cited by section, e.g.
  `sec. 2: Related Links`). The file type comes from the content, not the URL. HTML text is taken from the page's
  `<main>` element, with scripts, navigation, header, footer and hidden elements left out. An HTML page with no
  `published_date` takes its "Page Last Modified" date. HTML is versioned on its extracted text, so template or menu
  changes don't create a new version. Cached pages are served with a `sandbox` CSP, so scripts never run.
- Only `https://www.cms.gov` URLs are accepted, including after redirects. Files inside zips are addressed as
  `member_path`, with nested zips joined by `!`.
- `series` groups the versions of one publication line, and the latest publication in a series supersedes the rest.
  Re-ingesting a `(series, version_label)` with changed bytes adds version N+1 and keeps the old one. Every file is
  stored with its SHA-256.

## Meaning-based search
- Uses a local model (`BAAI/bge-small-en-v1.5` via fastembed/ONNX) with no API calls and no data leaving the machine.
  The first run downloads it (~130 MB) from Hugging Face into `data/models`. Set `CRIA_EMBED_MODEL` to try another
  fastembed model.
- Passages are embedded as short sentence windows (~500 characters) and each passage scores as its best window, so
  one relevant sentence inside a long passage still counts.
- Hybrid ranking uses weighted reciprocal-rank fusion (k = 60) of the top 50 keyword and top 50 meaning results, within the
  same filters.
- **CMS glossary** (`app/glossary.json`): plain-language phrases map to official terms, e.g. "trouble with daily
  activities" → frailty adjustment, "more thorough documentation than traditional Medicare" → MA coding pattern
  adjustment. Matched terms are added to both searches and listed on the results page with the phrase that
  triggered them. Compliance should own and curate this file.
- When glossary terms were added, hybrid ranking weights keyword ranks 2× meaning ranks
  (`CRIA_KEYWORD_WEIGHT_GLOSSARY`); otherwise they count equally (`CRIA_KEYWORD_WEIGHT`). Chosen on the main
  evaluation set only.
- **Year named in the question**: the same rule text repeats in every year's notice, so when a question names a
  year ("PY2027", "CY 2026", "2025") and no year filter is set, passages from that payment year's documents get one
  extra top-rank vote in the fusion (`CRIA_YEAR_WEIGHT`, default 1.0). It breaks ties between years without overriding
  relevance; the search page says which years it favoured.
- Draft quotes are chosen by meaning plus shared terms (with glossary terms added), then checked as verbatim, as
  before.
- If the model can't load (offline first run, or NumPy/fastembed missing or blocked, e.g. by Windows Application
  Control), search falls back to keywords and the page says so. Glossary expansion still applies to keyword search.
  NumPy is only imported when the model loads, so ingest, search, the review workflow and export all run without it;
  skip `python -m app.embed` on such machines.
- `python -m tests.eval_paraphrase` scores each mode on `tests/paraphrase_eval.json`: 10 tuning questions plus 8
  held-out questions that were frozen before the glossary was written (`--no-glossary` to compare). On the expanded
  109-document corpus, hybrid puts the correct passage in the top 5 for 9/10 tuning and 7/8 held-out questions (it
  was 10/10 and 7/8 on the original 11 documents; more years of near-identical text make ranking harder). Both sets were written by the same author, so
  real analyst questions are the true test.

## Limits (prototype)
- Meaning-based search helps with paraphrases but doesn't understand them. Some questions still miss; see the
  evaluation numbers. On a slow CPU, building the index takes about 1 second per passage (~5,100 passages in total).
- Effective dates and applicability come from regex rules and always need verifying.
- Sign-in is a name and role with no password; don't expose the app beyond localhost.
- No PHI and no automatic implementation. AI-written text appears only in chat answers and, when an analyst
  chooses, in a finding's Requirement field marked AI-drafted; never in the evidence summary.
- Chat answers are only as good as the 8 passages retrieved: if search misses the right passage, the answer will
  say the passages don't cover it (or answer from a weaker one). Check the "Passages searched" list.
- Most CMS risk adjustment HTML pages are link indexes with little prose; the key guidance is in the linked files.

## Layout
`app/ingest.py` fetch/version/index · `app/extract.py` chunking, dates, tags · `app/search.py` retrieval ·
`app/answer.py` chat answers · `app/workflow.py` lifecycle rules · `app/metrics.py` · `app/export.py` · `app/main.py` routes · `tests/`
