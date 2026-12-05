# Deploying Document QnA to Azure

`PLATFORM` in the backend settings picks the backend:

| | `PLATFORM=local` (default) | `PLATFORM=azure` |
|---|---|---|
| Files | `src/backend/data/uploads` | Blob Storage |
| Text and images | PyMuPDF / python-docx / Tesseract | Same as local by default (`AZURE_EXTRACTOR=local`). Optionally Document Intelligence (Layout), with images described by the vision model |
| Chunking | `indexing/chunking.py` | same code |
| Search | SQLite FTS5 keywords | AI Search: keyword + vector + semantic ranker |
| Answers | Extractive | Foundry chat model, answers only from the documents |
| Chat history | Browser localStorage | Cosmos DB, per user |
| Sign-in | none | Entra ID (optional, `AUTH_ENABLED`) |

## What gets created

`azd up` deploys `infra/main.bicep` into `rg-<environment>`:

- User-assigned managed identity. The app uses it for every Azure call.
- Storage account with two containers (`documents`, `document-images`) and a queue (`indexing-jobs`).
- AI Search (Basic, semantic ranker on).
- Cosmos DB (serverless), database `documentqna`, with three containers:
  - `conversations` (partition key `/userId`)
  - `documents`
  - `jobs` (items expire after 7 days)
- Foundry / AI Services account with two model deployments (`chat`, `embedding`). The same account provides Document Intelligence.
- App Service (Linux, Python 3.12) running the API.
- Static Web App hosting the React frontend.
- Log Analytics and Application Insights.
- Role assignments for the identity, and for you when azd supplies your principal id:
  - Blob Data Contributor and Queue Data Contributor on the storage account
  - Search Index Data Contributor and Search Service Contributor
  - Cognitive Services OpenAI User and Cognitive Services User
  - Cosmos DB Built-in Data Contributor
  - Monitoring Metrics Publisher (identity only)

Keys and local auth are disabled on Storage, Search, Cosmos DB, AI Services and Application Insights. The app gets only resource **names** as app settings; the code builds the endpoints from them (`azure_infra/clients.py`). To point the app at a different resource, change the app setting. No code change is needed.

## Why these choices

**Security**
- **Managed identity with keys turned off.** There are no secrets to store, leak or rotate. Each service grants access through role assignments, and the identity gets only the data roles it needs.
- **Only resource names in app settings.** The code builds endpoints from the names, so moving to a different resource means changing a setting, not the code.
- **Entra ID sign-in is optional** (`AUTH_ENABLED`). A team can try the app first and turn sign-in on when it holds real documents.

**Services**
- **Blob Storage + Storage Queue for indexing.** Uploads return right away and a background worker does the indexing. If the worker crashes, the queue message becomes visible again and the job is retried, up to 3 attempts, so no work is lost. A queue is cheaper and simpler than Service Bus for one producer and one consumer.
- **One Foundry / AI Services account** holds the chat model, the embedding model and Document Intelligence. That means one resource, one identity role and one endpoint to manage.
- **Text extraction with PyMuPDF by default, not Document Intelligence.** Document Intelligence is billed per page analysed, and every new version of a file is analysed again. Policy documents are mostly well-structured digital text, so the free local extractor (the same one `PLATFORM=local` uses) handles them well, and the language model and semantic ranker make up for rougher section splits. Set `azd env set EXTRACTOR document_intelligence` and run `azd provision` to switch to the Layout model when you need what it adds: proper table structure, headings in unnumbered documents, OCR for scanned pages (Tesseract isn't installed on App Service), and images described by the vision model. No new resource is needed, because the AI Services account already includes Document Intelligence.
- **AI Search, Basic tier, with hybrid search and the semantic ranker.** Keyword search catches exact policy terms, vectors catch synonyms ("staff" ≈ "employees"), and the ranker's score decides in code whether an answer is supported (`AZURE_MIN_RERANKER_SCORE`). Basic is the cheapest tier that supports the semantic ranker.
- **Cosmos DB serverless.** Chat history and job status are small and used in bursts, so paying per request beats provisioned throughput. Conversations are partitioned by user, so each user's history reads from one partition. Job records expire after 7 days.

**Hosting**
- **App Service (Linux, P0v3, Always On) for the API.** The indexing worker runs as a thread inside the API, and Always On stops it from going to sleep. That avoids a separate Functions app or container for a small team's workload.
- **Static Web App for the frontend.** Free hosting with a global CDN for a static React build, deployed separately from the API.
- **Log Analytics + Application Insights** collect logs and traces from one place, signed in with the managed identity.

**Deployment**
- **Bicep + `azd`.** The whole environment can be rebuilt from the repository with one command, and model names, tiers and capacities are parameters rather than hard-coded values.

## First deployment

Requires the [Azure Developer CLI](https://aka.ms/azd) and the Azure CLI.

```bash
az login
azd auth login
azd up            # asks for an environment name, subscription and region
```

1. Before deploying, check that the chat and embedding models in `infra/main.parameters.json` are available in your region.
   - Override them with `azd env set CHAT_MODEL_NAME ...`, `CHAT_MODEL_VERSION`, `EMBEDDING_MODEL_NAME` and `EMBEDDING_MODEL_VERSION`.
   - Use a vision-capable chat model, or set `AZURE_VISION_DEPLOYMENT` to a separate vision deployment.
2. `azd up` prints the web URL. The backend creates the search index on its first start.
3. Redeploy code only with `azd deploy`. Re-apply infrastructure changes with `azd provision`.

## Turning on Entra ID sign-in

```bash
./infra/scripts/setup-entra-auth.sh   # creates the API + SPA app registrations, sets AUTH_* in azd
azd provision                          # writes AUTH_ENABLED=true etc. to the App Service settings
```

The frontend reads the sign-in details from `GET /api/config`, so it needs no extra settings. Sign-in is ignored when `PLATFORM=local`.

## Running PLATFORM=azure on your machine

You need the data roles listed above. Bicep grants them to the account that ran `azd`.

1. Run `az login`.
2. Run `azd env get-values`. It lists the deployed names, which use the same variable names as the app.
3. Copy the `AZURE_*` lines into `src/backend/.env` and set `PLATFORM=azure`.
4. Leave `AZURE_CLIENT_ID` empty. The code then signs in with your `az login` account.
5. Start the app as usual: `npm start`.

## Notes

- **Re-indexing.** Bumping `AZURE_INDEX_VERSION` in `azure_infra/indexing.py` re-indexes all Azure documents on the next start.
- **Search tier.** The semantic ranker plan is `free`, which allows 1,000 queries a month. Set `azd env set SEMANTIC_RANKER_PLAN standard` for production.
- **Network access.** Every service currently accepts public traffic, authenticated with Entra ID only. For production, add private endpoints and VNet integration and turn public access off.
- **Telemetry.** `APPLICATIONINSIGHTS_CONNECTION_STRING` only says where to send telemetry. Local auth is off, so the managed identity signs the data in.
