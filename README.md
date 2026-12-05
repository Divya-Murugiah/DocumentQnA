# Document QnA

Ask questions about your team's policy and procedure documents, and get answers you can check.

## Start it

Requires Node.js and Python 3. From the project folder:

```bash
npm run setup && npm start
```

This installs everything, starts the backend (http://localhost:8000) and the frontend (http://localhost:5173), and opens the app in your browser. After the first run, `npm start` on its own is enough. Press `Ctrl+C` to stop.

## What I built

A React chat app with a FastAPI backend. By default it runs fully offline: SQLite, keyword search and extractive answers, with no AI model.

| Requirement | How it's met |
|---|---|
| Upload page with live status | Upload from the app; a progress bar follows the indexing job until it finishes. |
| Answers with exact passages | Each answer is the document's own text, with a citation showing file, section and page. Clicking it opens the source. |
| Say so when unsupported | Decided in code, not by a model. Every meaningful word in the question must exist in the documents, and the best section must cover at least half the question's words. Otherwise the app says it couldn't find an answer. |
| Background worker, no duplicates, clean replace, crash-safe | A worker thread indexes uploads. Files are identified by name + SHA-256 hash, so the same file isn't indexed twice. A changed file replaces the old version in one database transaction. Jobs are stored in the database and re-queued on restart. |
| Swappable retrieval and answering | `PLATFORM` in `src/backend/.env` picks the backend: `local` (keyword, extractive) or `azure` (hybrid search + language model). Both return the same response format. |
| Fast answers, page never freezes | Search uses SQLite's built-in full-text index. Indexing runs off the request path, so the app stays responsive while files are processed. |
| Simple API | See below. |
| One command to start | `npm run setup && npm start` |
| Azure infrastructure as code | Bicep templates in [infra/](infra/), deployable with `azd up`. Choices are explained in [infra/README.md](infra/README.md). |

## Sign-in

There's no login when running locally (`PLATFORM=local`). It's a single-user tool, chat history stays in your browser, and the header shows "Local mode" instead of a Login button. Sign-in with Microsoft Entra ID is only available in Azure mode, by setting `PLATFORM=azure` and `AUTH_ENABLED=true` in `src/backend/.env`. Each user then gets their own chat history and a Sign out button. Setup steps are in [infra/README.md](infra/README.md).

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/documents/upload` | Upload a file (PDF, DOCX, TXT, MD; up to 25 MB). Returns a job ID. |
| `GET` | `/api/documents/status/{job_id}` | Indexing progress for a job |
| `GET` | `/api/documents` | List indexed documents |
| `DELETE` | `/api/documents/{id}` | Delete a document |
| `GET` | `/api/documents/search?q=...` | Ask a question; returns answer passages with citations |

Interactive docs: http://localhost:8000/docs

## More detail

- How it works and why: [docs/CHATBOT_FLOW.md](docs/CHATBOT_FLOW.md)
- Azure deployment and design choices: [infra/README.md](infra/README.md)
