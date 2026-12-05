# How the chatbot works, end to end, and why

This document walks through what happens from the moment a file is uploaded to the moment an answer appears in the chat, and explains the reasoning behind each design decision.

For deployment details of the Azure version, see [infra/README.md](../infra/README.md).

---

## The requirement

> A small team keeps its policies and procedures as PDF and Markdown files. People waste time hunting through them and are often unsure whether the answer they found is current. Build a simple application where people can ask questions and get answers they can verify.

The app is expected to answer by **keyword-based extraction**: the answer is the document's own text, not generated text. For how each requirement is met, see the table in the [README](../README.md#what-i-built).

---

## Two modes, one codebase

`PLATFORM` in `src/backend/.env` picks the backend ([main.py](../src/backend/main.py)):

- **`local` (default)**: fully offline. SQLite, keyword search, extractive answers. This is the mode the assignment is assessed on, and most of this document describes it.
- **`azure`**: the same flow on Azure services, with semantic search and a language model. See [Azure mode: what changes](#azure-mode-what-changes).

Only the selected backend is imported, so running locally doesn't require any Azure SDKs. Both backends return the same response format, so the frontend works with either one unchanged.

---

## 1. Upload and indexing

```mermaid
flowchart TD
    A[User uploads file] --> B{Valid?<br/>PDF/DOCX/TXT/MD,<br/>not empty, ≤ 25 MB}
    B -- no --> X[Error shown to user]
    B -- yes --> C[Compute SHA-256 hash<br/>save file to uploads/]
    C --> D{Same name + same hash<br/>already indexed?}
    D -- yes --> E[200: 'Already uploaded'<br/>return existing document]
    D -- no --> F[Create job in indexing_jobs table<br/>status = queued]
    F --> G[202: return job ID]
    G --> H[Frontend polls<br/>/api/documents/status/job_id]

    F -.-> W[Background worker<br/>claims next queued job]
    W --> I[Extract text with page markers]
    I --> J[Read metadata header<br/>owner, version, effective, review]
    J --> K[Remove running headers/footers]
    K --> L[Split into sections by heading<br/>keep section number + page]
    L --> M[Replace old version in one transaction<br/>same document ID]
    M --> N[Job complete]
```

### Step by step

1. **Validate.** Only `.pdf`, `.docx`, `.txt` and `.md` are accepted, up to 25 MB. The file name is sanitised before it touches the file system.
2. **Hash and store.** The file is hashed with SHA-256 and saved as `<hash>-<filename>`.
3. **Check for duplicates.** If a document with the same name and hash is already indexed, the upload returns that document immediately (HTTP 200). Nothing is re-indexed.
4. **Queue a job.** Otherwise a row is added to the `indexing_jobs` table with status `queued`, and the API returns HTTP 202 with a job ID. The frontend polls the job's status to show a progress bar.
5. **Worker picks it up.** A single background thread takes the oldest queued job and marks it `processing`.
6. **Extract text.** PDFs are read page by page with PyMuPDF, and each page is tagged `[PAGE n]` so citations can show page numbers. If a page has almost no text (a scanned page), it is OCR'd with Tesseract. DOCX is read with python-docx; TXT and Markdown are read as UTF-8.
7. **Clean and split.** Metadata is read from the header, running headers and footers are removed, and the text is split into sections by heading (see decisions below). Sections are further split into small overlapping chunks for search, and each chunk points back to its section.
8. **Replace in one transaction.** If a document with this name already exists, its old sections and chunks are deleted and the new ones written in the same transaction, keeping the same document ID. Older stored files are cleaned up afterwards.

### Decisions

**Why DOCX and TXT as well as PDF and Markdown?**
The requirement names PDF and Markdown, but in practice policy documents are also kept as Word files and plain text. Supporting them cost little and avoids people having to convert files first.

**Why a background worker with a job queue in the database?**
This comes directly from the requirement. Storing the queue in SQLite instead of memory is what makes it crash-safe. If the process dies mid-job, the job stays marked `processing` in the database, and `recover_jobs()` puts it back to `queued` on the next startup. The upload request also stays fast, because a large PDF never blocks it.

**Why identify documents by name + hash?**
The hash detects an identical re-upload, so there are no duplicates and no wasted work. The name detects a new version of the same document, so the old version is replaced and not kept alongside it. Together they mean only one, the latest, version of each document is ever searchable. That is the most direct answer to "unsure whether the answer is current".

**Why split by headings and not fixed-size blocks?**
The aim is to keep each policy section intact and make citations meaningful. A fixed 500-character split can cut a section in the middle, separating eligibility criteria, conditions or exceptions from the rule they belong to. With keyword retrieval and extractive answers (no model to stitch pieces back together), that would produce incomplete answers. Keeping the section heading and page number with each chunk lets the citation name the document, section and page, so the user can check the answer against the original.

Headings are recognised as numbered titles (`5. Parental leave`), Markdown headings (`## Parental leave`), or short title-like lines. Numbered sub-items such as `5.1 Eligible employees…` are treated as body text, so a section isn't broken into fragments.

**Why remove running headers and footers?**
To prevent false keyword matches. Search uses SQLite FTS5 with BM25 ranking, so repeated text like "Company Confidential – Page 9 of 40" would add irrelevant matches, distort relevance scores and could even appear in an answer. A line is removed only if it sits in the top 3 or bottom 2 lines of a page, repeats on **3 or more pages** (ignoring page numbers), and is short. The threshold separates genuine headers and footers from real content that happens to repeat.

**Why read metadata lines separately?**
Lines like `Owner: HR | Version: 2.1 | Effective: 2026-01-01 | Review: 2027-01-01` describe the document, not the policy. They are stored as document metadata and are never returned as an answer. This gives visibility into how current a source is. It does not guarantee that a newer version doesn't exist somewhere outside the app.

**Why `INDEX_VERSION`?**
Chunking and indexing improved several times during development. Each document records the `INDEX_VERSION` it was indexed with. On startup, documents indexed with an older version are re-chunked automatically from their stored original files. Without this, old uploads would keep outdated chunks and answer quality would differ between old and new documents. Users never have to re-upload, and document IDs stay the same, so no duplicate records are created. The re-index runs on the worker thread, so it can't clash with an upload that is writing at the same time.

---

## 2. Answering a question

```mermaid
flowchart TD
    Q[User types a question] --> S{Small talk?<br/>hi, thanks, bye}
    S -- yes --> R[Reply in the browser<br/>no backend call]
    S -- "greeting + question" --> T[Strip the greeting]
    S -- no --> U
    T --> U[GET /api/documents/search]
    U --> V[Remove stop words<br/>stem remaining terms]
    V --> W{Every meaningful word<br/>found in some document?<br/>after typo correction}
    W -- no --> NF[Friendly 'not found'<br/>asks user to rephrase]
    W -- yes --> X[FTS5 search: all terms first,<br/>then any term]
    X --> Y[Score each section<br/>rare words weigh more,<br/>heading matches count double,<br/>adjacent-phrase bonus]
    Y --> Z{Section covers at least<br/>half the question's words?}
    Z -- no --> NF
    Z -- yes --> AA[Keep the best section<br/>plus only close runners-up]
    AA --> AB[Trim to the answer:<br/>section ≤ 600 / paragraph ≤ 500 /<br/>sentence window ≤ 400 chars]
    AB --> AC{'How many / how long'<br/>question?}
    AC -- yes --> AD[Highlight the quantity<br/>e.g. 'up to three days']
    AC -- no --> AE
    AD --> AE[Answer + citation chip:<br/>file · section · page]
```

### Step by step

1. **Small talk is handled in the browser.** Greetings, thanks, "how are you" and goodbyes are answered by [smallTalk.ts](../src/frontend/smallTalk.ts). If a greeting comes before a real question ("Hi, how many days of study leave?"), the greeting is stripped and the question is searched as usual.
2. **Normalise the question.** Stop words ("the", "how", "is"…) are removed and the remaining words are stemmed, so "claims" matches "claim".
3. **Check every meaningful word exists.** Each word must appear somewhere in the indexed documents. Typos of 5+ letters are corrected to the closest word in the documents ("parentel" → "parental"). Misspelt stop words ("manyy") are ignored. If a real word is still missing, the answer is **not found**.
4. **Search.** SQLite FTS5 first fetches chunks containing *all* the words, then chunks containing *any* of them, as a candidate pool.
5. **Score sections.** For each candidate section:
   - rarer words count for more (inverse document frequency), so "leave" in a leave policy counts for little and "annual" for a lot;
   - matches in the section heading count double;
   - words that only match the document or policy title count as shared context, because every section in that policy has them;
   - words appearing next to each other in the text ("leave records") get a bonus.
6. **Filter and pick.** A section must contain at least half the question's words. The top-scoring section wins. Other sections are kept only if they score close to it (within 75%). Another document is included only if it matches as many question words as the top answer.
7. **Trim to the answer.** If the section is short (≤ 600 characters) it is returned whole. Otherwise the best-matching paragraph (≤ 500) is used, or failing that, a window of whole sentences (≤ 400) around the best-matching sentence.
8. **Highlight quantities.** For "how many / how long / how much" questions, the amount ("up to three days", "within 30 days") is pulled out and highlighted, and sections without a quantity are dropped.
9. **Show the answer** with a citation chip for each source: file name, section label using the document's own numbering ("5. Parental leave"), and page number.

### Decisions

**Why keyword search and extractive answers, with no language model?**
That is the assignment's expectation. It also has useful side effects: answers are always the document's exact words, so nothing can be invented; behaviour is predictable and testable; it runs fully offline with no API cost; and documents never leave the machine.

**Why SQLite?**
To keep the app fully offline, serverless and self-contained, with no database server to install or run. It also helps that FTS5 and BM25 are built in, and that documents, sections, chunks and the job queue all live in one transactional file. That makes "replace cleanly" and "don't lose work" simple to guarantee.

**Why "not found" when a question word is missing, instead of best effort?**
Accuracy over coverage, because these are policy documents. With best-effort matching, the search could ignore an important word and return a section that matches only the remaining words. It would look relevant but not actually answer the question. For example, a question about a policy that doesn't exist would get a confident answer from a different policy. The not-found message is deliberately friendly and general: it asks the user to add detail or rephrase, and doesn't name the missing word.

**Why prefer one precise section over several?**
A user asking about one rule wants that rule, not every section that shares a few words with the question. The 75% closeness thresholds and the "half the words" coverage rule exist to keep extra, loosely related sections out of the answer.

**Why special handling for quantity questions?**
They are the most common questions about policies (leave days, retention periods, notice periods, deadlines). Returning a whole paragraph makes the user hunt for the number again, which is exactly the problem the app is meant to solve.

**Why limit answer length?**
To keep answers concise, relevant and easy to read in a chat bubble. The full text is always one click away through the citation.

**Why handle small talk in the browser?**
For a better conversational experience without unnecessary backend work. Because of the strict not-found rule, "hi" sent to the search would come back as "I couldn't find an answer to that in your documents", which feels broken.

---

## 3. Verifying the answer and chat history

**Citation chips and "open document".** Every answer shows the file, section and page. Clicking the chip opens the source: locally, the original file opens in the computer's default app (Preview, Word…); in Azure mode, the API returns a short-lived, read-only link that opens in a new tab. This is the "answers they can verify" requirement: checking the source is one click, not a search.

**Chat history in localStorage (local mode).** Local mode has no sign-in, so there is no user to attach history to on the server. Keeping it in the browser keeps the app lightweight, needs no extra storage, and keeps history private to that machine. Open tabs stay in sync with each other. In Azure mode, history is stored per signed-in user in Cosmos DB.

---

## Azure mode: what changes

The flow is the same; the services behind each step change.

| Step | Local | Azure |
|---|---|---|
| File storage | `data/uploads/` | Blob Storage |
| Job queue | `indexing_jobs` table in SQLite | Storage Queue + jobs in Cosmos DB |
| Crash safety | `recover_jobs()` re-queues on startup | A queue message reappears if not deleted; retried a limited number of times |
| Text extraction | PyMuPDF, python-docx, Tesseract OCR | Same as local by default, to avoid per-page cost. With `AZURE_EXTRACTOR=document_intelligence`: Document Intelligence (Layout), with images described by a vision model and indexed as text |
| Chunking | [chunking.py](../src/backend/indexing/chunking.py) | Same code |
| Search | SQLite FTS5 keywords | AI Search: keyword + vector (hybrid) + semantic ranker |
| Not found | Missing question word, or coverage < half | Semantic ranker score below a threshold (`AZURE_MIN_RERANKER_SCORE`, default 1.5 of 4) |
| Answer | Extracted text | Chat model, instructed to use **only** the retrieved sections, prefer one section, keep numbers exact, and treat document text as data, not instructions |
| Follow-up questions | Each question stands alone | Rewritten into a standalone question using recent chat history |
| Chat history | Browser localStorage | Cosmos DB, per user |
| Sign-in | None | Entra ID (optional, `AUTH_ENABLED`) |
| Hosting | One machine | Frontend on Static Web Apps, backend on App Service |

### Decisions

- **The strict "missing word → not found" rule applies only to local mode.** With embeddings and a semantic ranker, Azure mode understands synonyms ("staff" ≈ "employees"), so it uses a relevance-score threshold for not-found instead.
- **Text extraction reuses the local extractor by default.** Document Intelligence is billed per page, and policy documents are mostly clean digital text that PyMuPDF reads well. `AZURE_EXTRACTOR=document_intelligence` switches to the Layout model for scanned files, complex tables or image descriptions.
- **Managed identity everywhere, with keys disabled** on Storage, Search, Cosmos DB and AI Services. There are no secrets to leak or rotate.
- **Only resource names go in app settings.** The code builds the endpoints, so pointing the app at a different resource is a settings change, not a code change.
- **Sign-in is Azure-only** and controlled by a setting. Local mode is a single-user offline tool.
- **Frontend and backend are hosted separately**, so the API accepts cross-origin requests and bearer tokens.
- **Infrastructure as code** with Bicep and `azd up` ([azure.yaml](../azure.yaml), [infra/](../infra/)), so the whole environment can be recreated from the repository.

---

## Known limitations, and why they are acceptable

| Limitation | Why it's acceptable here |
|---|---|
| **No synonyms in local mode.** "staff" won't match a document that only says "employees". | A deliberate trade of coverage for accuracy, given the keyword-based expectation. The not-found message asks the user to rephrase. Azure mode matches by meaning. |
| **Images and diagrams in PDFs aren't understood locally.** OCR recovers text from scanned pages, but charts, flowcharts and pictures carry no searchable meaning. | The assignment is assessed on keyword extraction from text. Azure mode with `AZURE_EXTRACTOR=document_intelligence` describes images with a vision model and indexes the descriptions. |
| **Heading detection is heuristic.** Documents without numbered, Markdown or short title-style headings may split into less precise sections. | Policy documents are almost always structured this way, and there is no layout model offline. Azure mode with `AZURE_EXTRACTOR=document_intelligence` takes structure from Document Intelligence's layout analysis. |
| **Version and effective-date metadata is only available when the document has a header line for it, and isn't shown in the chat yet.** | How current an answer is mainly comes from clean replacement: only the latest upload of each document is searchable. Metadata is extracted and stored separately so it never pollutes answers. |
| **One worker thread; uploads are indexed one at a time.** | SQLite allows one writer at a time, and a single worker avoids write conflicts, including with the startup re-index. That is plenty for a small team's policy library. Azure mode uses a queue that can scale out. |
| **No sign-in or per-user access control in local mode.** | Local mode is a single-user, offline tool on one machine. Azure mode adds Entra ID sign-in. |
