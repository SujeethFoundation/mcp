# Sujeeth Foundation MCP Server

A Model Context Protocol (MCP) server that lets AI assistants search and read Sujeeth Foundation knowledge. It is a public, customer-facing service that sits in front of three Azure Function Apps and adds little logic of its own beyond combining results and flagging weak ones:

| Backend | Repo | What it provides |
|---|---|---|
| Web Search | `websearch` | MCP-filtered hybrid search and page text for approved Foundation and partner websites |
| Wiki Search | `wikisearch` | Keyword search excerpts for the GitHub wiki; `get_documents` reads selected pages |
| Ontology | `ontology` | Concepts, relationships, and which domains are approved |

## Platform architecture

The Sujeeth Foundation helps college students network into their first job through Career Circles, a six-week mentorship program. Students, mentors and partners use two front ends, the static site at sujeeth.org and a Power Pages portal, both on one Dataverse environment. Azure Function apps add chat, knowledge search, payments, short links and texting. The Dataverse side (Base Camp, circles, book requests, surveys, credentials, the Career Ascent course) ships as Dataverse solutions and has no repo.

| Repo (README) | Role |
|---|---|
| [`sujeethfoundation.github.io`](https://github.com/SujeethFoundation/sujeethfoundation.github.io/blob/main/README.md) | Website at sujeeth.org, wiki, Discussions, course player and Power Pages CSS |
| [`chat`](https://github.com/SujeethFoundation/chat/blob/main/README.md) | Chat API behind the site's assistant widget |
| [`mcp`](https://github.com/SujeethFoundation/mcp/blob/main/README.md) | MCP server (Career Compass) that AI assistants use to search Foundation knowledge |
| [`ontology`](https://github.com/SujeethFoundation/ontology/blob/main/README.md) | Concept graph and governance: concepts, approved domains, Feelings API |
| [`websearch`](https://github.com/SujeethFoundation/websearch/blob/main/README.md) | Crawler and hybrid search over ontology-approved websites |
| [`wikisearch`](https://github.com/SujeethFoundation/wikisearch/blob/main/README.md) | Keyword search over the GitHub wiki |
| [`payments`](https://github.com/SujeethFoundation/payments/blob/main/README.md) | PayPal checkout and webhook for online courses |
| [`shortener`](https://github.com/SujeethFoundation/shortener/blob/main/README.md) | Link shortener for go.sujeeth.org |
| [`acs-sms-bot`](https://github.com/SujeethFoundation/acs-sms-bot/blob/main/readme.md) | Texting through Azure Communication Services |

Architecture docs, in the website repo's `architecture/` folder: [platform architecture](https://github.com/SujeethFoundation/sujeethfoundation.github.io/blob/main/architecture/platform-architecture.md) (repos, Azure apps, how they connect), [data model and portal](https://github.com/SujeethFoundation/sujeethfoundation.github.io/blob/main/architecture/platform-data-model-and-portal.md) (Dataverse tables, solutions, Power Pages) and [business architecture](https://github.com/SujeethFoundation/sujeethfoundation.github.io/blob/main/architecture/business-architecture.md) (vision, assumptions, tests). This block is the same in every repo's README; the canonical copy is in the platform architecture doc.

**This repo:** called by the Foundation's chat agent (the `chat` repo) and by hosted AI assistants such as Claude and ChatGPT. It calls `ontology`, `websearch` and `wikisearch`. The MCP endpoint is `/mcp` on whatever host serves it: `http://127.0.0.1:8000/mcp` locally and `https://mcp.sujeeth.org/mcp` in production.

## Tools

**Public tools** (always available):

| Tool | Use it to |
|---|---|
| `search_sujeeth_foundation` | The main tool. Resolves the question and approved domains through the ontology, sends those filters to website search, searches the wiki, de-duplicates by URL, and reports whether the answer needs clarification or a service failed |
| `get_documents` | Read more of the results. Pass up to `MAX_BATCH_DOCUMENTS` (default 2) `urls` exactly as returned, in one call (they are read at the same time). `max_chars` defaults to `DOCUMENT_DEFAULT_CHARS` (12000) and is at most 20000. A page is read once and kept for 15 minutes whatever size is asked for. Foundation sites and the wiki return page text; third-party sites return a short excerpt only |
| `search_website` | Search ontology-approved websites only |
| `search_wiki` | Search the GitHub wiki only |

**MCP resolves before search.** `search_sujeeth_foundation` sends the question and compact ontology vocabulary and relationship graph to the configured Azure GPT-6 Luna deployment. The model identifies direct concepts, useful related concepts, and query variants. MCP accepts only concept IDs present in the ontology, allows related concepts only when an enabled ontology relationship supports retrieval, and derives searchable domains from those validated concepts. MCP sends the primary query, its variants, and shared approved filters in one request to Websearch and one to Wiki Search. A failed model call is a service failure, never an out-of-scope refusal. An actual no-concept match returns the exact refusal message without searching. If Websearch fails, Wiki Search results are still returned with `status: partial`. `retrieval.website_candidates` and `retrieval.wiki_candidates` count what each source found before the best results were chosen across sources; `count` is what the response returns.

**Feelings frameworks and the search filter.** The Feelings API ranks frameworks for a feeling and flags each with `intent_match` and a guardrail (for example "only foreground when an interview is mentioned"). All of them stay in `matched_concepts` and `feelings_route.frameworks`, so the agent sees them and their guardrails. Only the ones with `intent_match: true` join the concepts sent to Websearch and Wiki Search (`resolution.search_concepts`) and the domains derived from them. When the question has no other concept, all of them are used, so a feelings-only question still searches.

**Carried context.** A caller may pass `retrieval_context` (`feeling`, `career_context`, optional `source`). The model gets the feeling and career context as one active context and does not see `source`, so context taken from a summary counts the same as context from the last turn. When the career context is an ontology concept, it goes into the candidate packet, so a short follow-up such as "is there an easy way to research a person?" after networking resolves to networking. The model still ignores the context when the question is about something else.


**Local resolution skips the model for clear questions.** The model call is the slowest step before a search, and most of what it does is mechanical. When a question names exactly one concept in the ontology's own words, MCP builds the plan from the ontology and does not call the model: the concept, the concepts its enabled `expand`/`boost` relationships link (at most `MCP_LOCAL_RESOLVE_MAX_RELATED`), and up to two variants taken from that concept's query phrases and multi-word aliases, with the visitor's question always first. It takes about 2 ms. The model still decides every case that is not clear: nothing matched (the out-of-scope call), more than one concept or two concepts naming the same words, a feeling or a `retrieval_context` for the matched topic, a word the ontology lists as ambiguous (unless it is part of the matched phrase, like "Career Circle"), a leftover word that names another concept ("resume" in "resume and interview prep"), and questions over `MCP_LOCAL_RESOLVE_MAX_WORDS` words or with more than one sentence. A one-word alias counts only when it is five letters or more and not a common word. Ontology definitions are not used as variants. `/status` reports how many resolutions were `ontology`, how many were `model`, and why the rest were sent on (`ontology_resolution.skipped`), and each search's timings carry `ontology_resolved_by`. Set `MCP_LOCAL_RESOLVE=false` to send every question to the model, as before.

**The results contract.** `search_sujeeth_foundation` returns exactly `SEARCH_RESULT_COUNT` results (6 by default) for an in-scope question, and every one is an excerpt. `assemble_results` fills seats in this order, each only when relevant, and labels each result with its `slot` and `rank`:

| Slot | Seats | Filled when |
|---|---|---|
| `pinned` | 1 | A quick link from the ontology (`quick_links`) names only concepts the question matched directly ("week 3" and "slides" pin the Week 3 presentation; "week 3" alone does not), else the top best bet |
| `feelings` | 1 | The plan has a feeling query: its top hit |
| `spotlight` | 1 | The top spotlight story |
| `wiki` | 1 | The top wiki page: the overview, or a specific page when wikisearch ranks it first |
| `web` | the rest | Always. Picked across sources, at most `MAX_RESULTS_PER_DOMAIN` from any one |

A seat with no candidate goes to web, and a web shortfall is backfilled from leftover wiki pages and then from the per-source cap, so the count holds. A page appears once. The response carries `contract: {version, slots}`. `search_website` and `search_wiki` put a matching quick link first. Quick links are fetched from the ontology app's `/api/ontology/quick-links` with each catalog refresh (the slim catalog leaves them out), and a question that is exactly a quick link's concepts is resolved locally without the model. The spec is `claude/results-contract-spec.md` in the Sujeeth.org project.

**Related searches.** The MCP model produces three topic query variants, plus one feeling query when a feeling is anchored to a career topic, for the same user question. MCP sends those variants together in one request to each search service. Same-topic variants can also be supplied with `more_queries`; separate topics should use separate tool calls so each gets its own ontology validation and filters.


All search tools return excerpts. They do not fetch page text automatically. The Chat Agent calls `get_documents` for selected result URLs when the excerpts do not answer the question. The tool descriptions and server instructions that agents read are built from one set of constants in `mcp_server.py`.


**Admin tools** (hidden unless `MCP_ADMIN_TOOLS=true`, which is meant for local testing): `check_services`, `resolve_ontology`, `get_ontology_context`. They expose backend health and the ontology's internal structure, so they are off in production.

**Tool annotations.** Every tool in `tools/list` carries `readOnlyHint: true` and `destructiveHint: false`, because none of them writes anything. `openWorldHint` is `true` for `search_sujeeth_foundation`, `search_website` and `get_documents` (results can come from approved third-party websites) and `false` for `search_wiki` and the admin tools (Foundation-owned data only). `tests/test_tool_annotations.py` checks all of this.

### What the results tell the agent

- `out_of_scope` and `message`: set when no ontology concept matched, which means the question is not about the Foundation. `status` is `out_of_scope`, `results` is empty (the wiki's keyword hits are dropped too), and the agent is told to reply with `message` as written ("That's outside what I can help with. I'm here to help you get ready for your first job: career guidance, interview prep, resume feedback, and how to build a network of professionals. If you want to mentor, give, or bring Career Circles to your school, ask me about that too.") and nothing from general knowledge. A backend outage is never a refusal.
- `needs_clarification` and `suggested_question`: set only when two weaker concept matches are nearly tied and the ontology does not link them, so they could conflict ("Are you asking about A or B?"). Explicit matches (for example both "Sujeeth Foundation" and "donation" named in the question) are not treated as ambiguity. A matched question with weak or empty results is not a reason to ask: `reasons` records it and the agent says nothing was found and points to sujeeth.org.
- `service_degraded` and `service_errors`: set when a backend failed. The agent is told results may be incomplete, to tell the user, and not to treat missing results as proof that nothing exists. An outage never turns into a question asking the customer to rephrase.
- `agent_instructions`: every result tells the agent to cite URLs, never to search outside ontology-approved domains, and to quote program statistics (counts, rates, placement or engagement figures) only from a result on sujeeth.org (subdomains such as topics.sujeeth.org count), with its url. Statistics from the wiki or third-party pages are never quoted; the agent points to sujeeth.org instead.
- Results carry `slot`, `rank`, `source`, `url`, `snippet`, `score`, `domain`, `concepts`, and `chunk_id`. A quick link has `source: quick_link`. Scores come from different engines for website and wiki results and cannot be compared.

### What is never returned

- Wiki pages about recorded circle sessions (recording links, meeting summaries). They are filtered here and in `wikisearch`.
- Full text from third-party sites. `get_documents` returns only a short excerpt for them, with a note to link to the source.
- Function keys, internal URLs, or backend error details. Errors return only an HTTP status or a general message.

## REST API

Every tool is also a plain HTTP resource, for callers that do not speak MCP (scripts, no-code platforms, a browser). `rest_api.py` builds the routes from whatever tools are registered, so a new tool needs no REST code. Calls run through the same `FastMCP.call_tool` path as `/mcp`, behind the same rate limits.

| Request | Does |
|---|---|
| `GET /api/tools` | Lists tools: name, title, description, annotations, `input_schema` |
| `GET /api/tools/{name}` | Describes one tool |
| `POST /api/tools/{name}` | Calls it. The JSON body is the tool's arguments |
| `GET /api/tools/{name}?query=...` | Calls a tool whose `readOnlyHint` is true (all of them today). Types come from the schema: `?limit=5`, arrays as repeated parameters (`?urls=a&urls=b`), objects as JSON (`?retrieval_context={"feeling":"nervous"}`) |
| `GET /api/openapi.json` | OpenAPI 3.1 description of the list and POST routes (the GET-with-query form works but is left out of it), with contact details, a `servers` entry (`MCP_PUBLIC_URL`, default `https://mcp.sujeeth.org`), tags (`Search`, `Documents`) and concrete response schemas, for Power Platform and Copilot import |

```
curl "https://mcp.sujeeth.org/api/tools/search_sujeeth_foundation?query=what+is+a+career+circle"
curl -X POST https://mcp.sujeeth.org/api/tools/get_documents -H "content-type: application/json" -d '{"urls":["https://sujeeth.org/..."]}'
```

Status codes: `200` result, `400` body or query value is malformed, `404` unknown tool, `405` GET on a tool that is not read-only, `422` arguments fail the tool's input schema (the response names each field), `500` the tool raised. A tool's own error answer (an empty query, an unreachable backend) is still `200` with `{"error": ...}`, the same text an MCP client receives. `MCP_ADMIN_TOOLS=true` adds the admin tools here too. Set `MCP_REST_API=false` to serve MCP only, or `MCP_REST_PREFIX` to move the routes.

## Run locally (Windows PowerShell)

Requirements: Python 3.10 or newer.

```powershell
git clone https://github.com/SujeethFoundation/mcp.git
cd mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

If `pip.exe` fails with "Access is denied", run it through Python as shown (`python -m pip`).

The server reads **environment variables** (or a `local.settings.json` file with a `Values` object, which is gitignored). It does **not** read a `.env` file, even though `.env.example` lists the names. Set the keys in the same PowerShell window you start the server from:

```powershell
foreach ($n in "WEBSEARCH_FUNCTION_KEY","WIKISEARCH_FUNCTION_KEY","ONTOLOGY_FUNCTION_KEY") {
    $s = Read-Host $n -AsSecureString
    Set-Item "Env:$n" ([System.Net.NetworkCredential]::new("", $s).Password)
}
$env:MCP_ADMIN_TOOLS = "true"     # optional: show the three admin tools while testing
python .\mcp_server.py
```

Check that the port is listening with `Test-NetConnection 127.0.0.1 -Port 8000`. Connect an MCP inspector (for example `npx @mcpjam/inspector@latest` or `npx @modelcontextprotocol/inspector`) to `http://127.0.0.1:8000/mcp`.

## Timeouts and caches

One budget, passed down, so every layer hears back from the one below it before it gives up, and no backend keeps
working for a caller that has left.

| Layer | Limit | What happens at the limit |
|---|---|---|
| Agent tool call | the agent's own limit (keep above 30 s) | the agent answers without the tool |
| MCP, one backend call in all | `MCP_TOPIC_QUERIES` | `1` | Topic wordings sent to the search apps per search, plus the plan's feeling query when it has one. The model's first rewrite goes first (usually a better search than the visitor's own sentence), then the question, then the other rewrites and the agent's `more_queries`. Each query is a full ranking pass on the website search app, so `1` is about 3-4x less work there than before. `0` sends every query, as before. The response's `queries` lists what was searched |
| `MCP_REQUEST_TIMEOUT` 30 s | MCP answers with what it has (`status: partial`) |
| MCP, one try | `MCP_TRY_TIMEOUT_SECONDS` 20 s, or the time left | sends `X-Request-Budget-Ms` = this less 1 s |
| Search app, one request | `SEARCH_DEADLINE_SECONDS` 20 s, or the caller's budget if shorter | stops between stages, 503 `search_deadline` |
| Search app, wait for a slot | `SEARCH_QUEUE_TIMEOUT_SECONDS` 5 s, or the budget if shorter | 503 `search_queue_timeout` |

Retries (`MCP_RETRY_*`): a 503 for loading is tried again with the same request; a 503 for busy or out of time is tried
again with one query fewer; a connection that never arrived is tried again. A read timeout is not sent again: the backend
got the request, so a second copy only adds load. After any of these failures, before a retry, MCP first looks for the
stored answer of a similar question (`MCP_ANSWER_FALLBACK_SIMILARITY`, 0.90 then 0.85), and tells the agent the results
answer a closely related question. Identical searches that arrive at the same time on one instance share one call to the
search app (`answer_joined` in the timings).

Caches: each thing is kept in memory on the instance, in front of one shared table, for an hour.

| What | Memory (per instance) | Shared table | Keyed by |
|---|---|---|---|
| Ontology plan | `MCP_ONTOLOGY_PLAN_CACHE_SECONDS` 3600, 10,000 | `mcpplans`, `MCP_PLAN_STORE_SECONDS` 3600 | question, ontology version, model, context |
| Question embedding (similar plans) | `MCP_PLAN_SIMILARITY_ENTRIES` 10,000 | `mcpplanvectors`, same lifetime | ontology version, model, context |
| Website search answer | `SEARCH_CACHE_SECONDS` 3600, 2,000 (whole tool response) | `mcpanswers`, `MCP_ANSWER_STORE_SECONDS` 3600 | the plan, not the wording |
| Page text (`get_documents`) | `DOCUMENT_CACHE_SECONDS` 900, 300 | none | url |

Each website search request also carries `best_bet_domains` (the selected domains the ontology marks `manual_only`), so the
search app's search path never calls the ontology app. The search app keeps only a per-instance answer cache (cleared when its index changes) and its 30-day question-embedding
cache; answers shared between instances live here, keyed by plan. Expired table rows are swept in the background.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| `WEBSEARCH_FUNCTION_KEY`, `WIKISEARCH_FUNCTION_KEY`, `ONTOLOGY_FUNCTION_KEY` | none | Function (host) keys for each app. A missing key makes calls to that app fail with HTTP 401 |
| `WEBSEARCH_URL`, `WIKISEARCH_URL`, `ONTOLOGY_URL` | the deployed apps | Base URLs |
| `MCP_ONTOLOGY_URL` | not set | A raw ontology file URL. When set, it is the only source of the ontology for MCP's resolver and relationship checks. When not set, MCP reads the slim catalog from `ONTOLOGY_URL` (`/api/ontology/catalog`, sent with `ONTOLOGY_FUNCTION_KEY`) and falls back to the file on the `main` branch of `SujeethFoundation/ontology` if the app does not answer |
| `MCP_ONTOLOGY_CATALOG` | `true` | Set to `false` to skip the slim catalog and read the GitHub file |
| `MCP_ONTOLOGY_BACKGROUND_REFRESH` | `true` | The catalog refreshes every 5 minutes with a conditional request (304 when unchanged). Once one is loaded, a due refresh runs in the background so no question waits on the ontology app; only the first load is on a question's path, one at a time. Set to `false` to refresh on the question's path. `/status` shows `ontology_catalog` loads, 304s, failures and age |
| `SEARCH_MAX_QUERIES` | `4` | Searches one tool call may combine (the question plus `more_queries`), 4 to 5 |
| `SEARCH_CANDIDATE_POOL` | `20` | Website results asked for before the results contract picks its seats |
| `SEARCH_CACHE_MAX_ENTRIES` / `DOCUMENT_CACHE_MAX_ENTRIES` | `2000` / `300` | Size caps of the in-memory search and `get_documents` caches |
| `REPLY_FORMAT` | `structured` | How a tool reply travels: `structured` (structuredContent only), `text`, or `both` |
| `WARMUP_QUERIES`, `WARMUP_INTERVAL_SECONDS`, `WARMUP_DELAY_SECONDS`, `WARMUP_PAGES_PER_QUERY` | built-in list, `300`, `10`, `2` | Background searches that keep the search apps and page cache warm. `WARMUP_ENABLED=false` turns them off; `WARMUP_INTERVAL_SECONDS=0` warms once at start |
| `OPENAI_APPS_CHALLENGE_TOKEN` | the current token | Domain verification token served for the OpenAI Apps directory |

The slim catalog does not carry the search domains. When the catalog has no `domains`, MCP also reads `/api/ontology/domains?search_enabled=true` (once per catalog refresh, five minutes) and keeps each domain with its associated concepts. If that read fails, MCP keeps the last known domains, or none, and asks again in about 30 seconds.
| `MCP_ONTOLOGY_MODEL_ENDPOINT` | empty (required) | Azure OpenAI / Foundry resource endpoint. Accepts a resource base URL, `/openai/v1` base, or full `/openai/v1/responses` URL; MCP normalizes it to the Responses endpoint |
| `MCP_ONTOLOGY_MODEL_API_KEY` | empty (required) | Secret key for the Azure model endpoint. Store it as a Function App setting or in ignored local settings; never commit it |
| `MCP_ONTOLOGY_MODEL_NAME` | `gpt-6-luna` | Deployed Azure model name used for ontology resolution and query generation |
| `MCP_ONTOLOGY_MODEL_TIMEOUT_SECONDS` | `25` | Maximum wait for one ontology-resolution request |
| `MCP_ONTOLOGY_REASONING_EFFORT` | `low` | Azure Responses API reasoning effort for ontology routing (`low`, `medium`, `high`, `xhigh`, or `max`); keep the value supported by the deployed model |
| `MCP_ONTOLOGY_MODEL_MAX_OUTPUT_TOKENS` | `600` | Output-token ceiling for the structured ontology plan. At 400 some plans were cut off mid-JSON (`JSONDecodeError: Unterminated string`) and the search ran without a plan |
| `MCP_ONTOLOGY_MODEL_MAX_CONCURRENCY` | `4` | Maximum simultaneous Luna calls per MCP instance; excess resolutions wait |
| `MCP_ONTOLOGY_MODEL_RETRY_ATTEMPTS` | `3` | Total attempts for a Luna HTTP 429, subject to the model timeout |
| `MCP_ONTOLOGY_MODEL_RETRY_MAX_WAIT_SECONDS` | `5` | Maximum wait before one Luna retry; MCP honors `retry-after-ms` and adds jitter |
| `MCP_ONTOLOGY_MODEL_CANDIDATE_LIMIT` | `8` | Maximum locally matched concepts sent to Luna before one-hop relationship expansion |
| `MCP_ONTOLOGY_MODEL_RELATIONSHIP_LIMIT` | `24` | Maximum one-hop relationships in a Luna candidate packet |
| `MCP_SUGGESTED_TOOLS_MAX` | `2` | Most tools offered with one answer (`suggested_tools`); `0` turns tool suggestions off |
| `MCP_ONTOLOGY_MODEL_DEFINITION_MAX_CHARS` | `240` | Maximum definition characters sent for a directly matched concept |
| `MCP_LOCAL_RESOLVE` | `true` | Build the plan from the ontology alone, with no model call, when a question names exactly one concept and nothing makes it uncertain. `false` sends every question to the model |
| `MCP_LOCAL_RESOLVE_MAX_WORDS` | `25` | Longest question (in words) the local path will take; longer ones go to the model |
| `MCP_LOCAL_RESOLVE_MAX_RELATED` | `2` | Most related concepts the local path adds through enabled `expand`/`boost` relationships (`0` adds none) |
| `MCP_ONTOLOGY_PLAN_CACHE_SECONDS` | `3600` | How long each MCP instance reuses a validated ontology plan for a normalized query and ontology version; `0` disables it |
| `MCP_ONTOLOGY_PLAN_CACHE_MAX_ENTRIES` | `10000` | Maximum cached ontology plans per MCP instance before older entries are evicted |
| `MCP_HOST` | `127.0.0.1` locally; `0.0.0.0` when running on Azure | Interface to listen on. It must not be `127.0.0.1` behind a custom domain, because requests for another host name are then rejected with HTTP 421 |
| `MCP_PORT` | `FUNCTIONS_CUSTOMHANDLER_PORT`, `PORT`, or `WEBSITES_PORT` if set, else `8000` | Port. On Azure Functions it must equal `port` in `host.json` (8000), so set it explicitly |
| `MCP_ADMIN_TOOLS` | `false` | Show the admin tools |
| `MCP_STATELESS` | `true` | No in-memory sessions, so any instance can answer any request |
| `MCP_RATE_LIMIT_PER_IP` | `120` | Requests per minute per client address for ordinary callers (0 turns it off) |
| `MCP_RATE_LIMIT_TRUSTED_PER_IP` | `1200` | Requests per minute per address for trusted callers: AI providers and our Foundry project (0 turns it off) |
| `MCP_TOOL_THREADS` | `32` | Worker threads that run tool calls. Each search waits on the search apps, so tools run off the event loop; this is how many can be in progress at once in one instance |
| `MCP_RATE_LIMIT_GLOBAL` | `600` | Requests per minute across all clients, trusted or not (0 turns it off) |
| `MCP_TRUSTED_RANGES` | `160.79.104.0/21` | Comma-separated CIDR ranges that count as trusted. Default is Anthropic's published outbound range. `none` clears it |
| `MCP_TRUSTED_RANGE_URLS` | OpenAI's ChatGPT connectors manifest (`https://openai.com/chatgpt-connectors.json`) | Comma-separated URLs of JSON manifests of ranges (`{"prefixes":[{"ipv4Prefix":"..."}]}`), read at start and refreshed daily. `none` turns it off |
| `MCP_TRUSTED_REFRESH_SECONDS` | `86400` | How often the manifests are read again. A failed read keeps the last good ranges |
| `MCP_TRUSTED_KEY` | empty (off) | Shared secret. A caller that sends it in the header below counts as trusted. Use it for the Foundry project |
| `MCP_TRUSTED_KEY_HEADER` | `x-mcp-client-key` | Name of the header that carries that secret |
| `MCP_TRUSTED_USER_AGENTS` | empty (off) | Optional regular expression. A matching User-Agent counts as trusted. It can be faked, so it only picks the bucket |
| `MCP_REQUEST_TIMEOUT` | `30` | Seconds MCP gives one backend call in all, retries included. Keep it under the agent's own tool timeout |
| `MCP_RETRY_ATTEMPTS` | `4` | Tries in all (the first included) for a call to the website search app that is refused with HTTP 503 (an instance still loading its index, when `LOCAL_INDEX_FAIL_FAST` is on there), busy or out of time, or cannot be reached. A read timeout is not retried. `1` turns retries off. All tries together stay within `MCP_REQUEST_TIMEOUT` |
| `MCP_RETRY_DEFAULT_WAIT_SECONDS` | `3` | Wait before a retry when the 503 has no `Retry-After` header, and after a connection error |
| `MCP_PLAN_STORE_SECONDS`, `MCP_PLAN_STORE_TABLE`, `MCP_PLAN_STORE_CONNECTION` | `3600`, `mcpplans`, `AzureWebJobsStorage` | A Table Storage table shared by every MCP instance that keeps the ontology plans the model built, so a repeat or retry of a question that lands on another instance does not call the model again (the per-instance memory cache still comes first). `0` seconds turns it off. It is off too when there is no storage connection string: an app that uses an identity-based `AzureWebJobsStorage__accountName` setting needs `MCP_PLAN_STORE_CONNECTION` set. A slow or failing table is skipped for 30 s. `/status` counts plans served from it as `shared` |
| `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DIMENSIONS`, `MCP_PLAN_EMBED_TIMEOUT_SECONDS` | none, none, `sf-embeddings`, `1536`, `2` | The embedding deployment, the same one the search app uses. Without endpoint and key, similar-plan matching is off |
| `MCP_PLAN_REUSE_SIMILARITY`, `MCP_PLAN_SIMILARITY_ENTRIES` | `0`, `10000` | Variations of a question usually resolve to the same plan. With the embedding settings present, each question that goes to the model logs `plan_similarity sim=… same_concepts=…` for its nearest earlier question (in the same ontology version, model and conversation context), so you can read how often a given similarity agrees with the model. `0` only measures. A value such as `0.95` reuses the nearest plan at or above it instead of calling the model: the question's own wording stays first in the search queries, and plans that were out of scope, asked for clarification or had a degraded Feelings route are never borrowed. A similarity is a distance, not a probability. `/status` counts reused plans as `similar` |
| `MCP_PLAN_VECTOR_TABLE` | `mcpplanvectors` | The table that shares question embeddings between MCP instances, so similar-question matching works across instances. One small row per question (its 256-number vector and where its plan is in the plan table), one partition per ontology version, model and conversation context. An instance reads a partition at most once a minute and compares in memory; the plan is fetched only when a row is close enough to use. Uses `MCP_PLAN_STORE_CONNECTION` and `MCP_PLAN_STORE_SECONDS`. A failing table is skipped for 30 s |
| `MCP_ANSWER_STORE_SECONDS`, `MCP_ANSWER_STORE_TABLE` | `3600`, `mcpanswers` | A Table Storage table that shares finished website searches between MCP instances and between questions that share an ontology plan. The row key is the plan (ontology version, concepts, domains, the plan's own queries, limit), not the question's wording, so two phrasings that resolve to the same plan reuse one search; a plan that adds no queries of its own is keyed by the question. Keyword-only, partial, empty and shrunk-retry answers are not stored; answers over about 60 KB are dropped. Uses `MCP_PLAN_STORE_CONNECTION`; expired rows are swept like the plan table. A hit shows `answer_shared` in the timings |
| `MCP_ANSWER_FALLBACK_SIMILARITY` | `0.90,0.85` | When the search app fails (busy, still loading, unreachable), MCP answers from the stored search of the nearest earlier question instead of calling it again. One similarity per failure, the last repeating: `0.90` after the first failure, `0.85` after the second. It embeds the question (not a search app call), finds the nearest earlier question's plan, and reads that plan's stored answer from the answer table; no stored answer or nothing close enough means the usual retries. The response carries `retrieval.answer_from_similar` (the similarity), the log line `answer_fallback sim=…`, and is never written back to the answer table. Needs the embedding settings, the plan-similarity tables and `MCP_ANSWER_STORE_SECONDS`. Empty or `0` turns it off |
| `MCP_OUTCOME_LOG_DAYS`, `MCP_OUTCOME_LOG_TABLE`, `MCP_OUTCOME_LOG_SAMPLE`, `MCP_OUTCOME_LOG_MAX_ROWS_PER_DAY` | `90`, `mcpoutcomes`, `0.02`, `5000` | An anonymous log of what became of each question, used to find where the ontology falls short (see `outcome_log.py`). Each search that is out of scope, asked to clarify, found nothing good, or hit a service failure writes one row (`mcpoutcomes`): the question with emails, links, phone numbers and long numbers removed, the outcome, the concepts the question itself matched (not the related concepts or feelings frameworks added to the search), how it was resolved (`ontology`, `model`, `cache`), the ontology version and the result count. A sample (`0.02`) of answered questions is kept too, so the weekly review can spot confident answers that were wrong. Every outcome is also counted per instance and day in `mcpoutcomescounts` (one row per instance, day, outcome and ontology version, so no two writers share a row), which gives true rates and lets the weekly report show whether a merged ontology change moved the miss rate. Not stored: any user, session or address, and any question over 300 characters (usually pasted text such as a resume). Rows expire after `MCP_OUTCOME_LOG_DAYS` and are swept like the plan table; `0` turns the log off, and it is off with no storage connection. Writes run on a background thread after the reply is built, a slow or failing table is skipped for 30 s, and a failure never reaches the caller. At most `MCP_OUTCOME_LOG_MAX_ROWS_PER_DAY` rows per instance per day, so a load test cannot flood it. `/status` shows `outcome_log` counters. Uses `MCP_PLAN_STORE_CONNECTION`. A service failure is logged as `service_error`, never as a gap in the ontology. The row and count fields and the outcome names are the contract with the weekly miner in the ontology repo (`tools/ontology_miner.py`); change them together with it, and `tests/test_outcome_log.py` pins them |
| `MCP_TRY_TIMEOUT_SECONDS` | `20` | The longest one try of a backend call may take, never more than what is left of `MCP_REQUEST_TIMEOUT`. Each try sends `X-Request-Budget-Ms` (this less a second) so the search app stops and answers before MCP gives up. Match it to the search app's `SEARCH_DEADLINE_SECONDS`. `MCP_WEBSEARCH_TRY_TIMEOUT_SECONDS` is the older name and still works |
| `MCP_RETRY_SHRINK_QUERIES` | `true` | When the search app refuses because it is overloaded (`search_queue_timeout` or `search_deadline`) or a try times out, the retry sends one query fewer (the last, so the feeling query goes first), down to the question alone. Each query is a full search on the search app, so a lighter request is cheaper for it. A 503 for a still-loading index is retried unchanged. The result's `queries` lists what the last try carried |
| `MCP_RETRY_MAX_WAIT_SECONDS` | `8` | Longest single wait, whatever `Retry-After` says |
| `MCP_RETRY_MIN_ATTEMPT_SECONDS` | `4` | A retry is made only if at least this much of the timeout would be left after the wait |
| `WIKI_EXCLUDE_TITLE_PATTERN` | circle-session pattern | Wiki pages to drop from results |
| `LOCAL_SETTINGS_PATH` | `local.settings.json` | Optional settings file |

Never commit keys. Rotate any key that has been pasted into chat, a URL, or a commit.

## Deploy to Azure Functions (Flex Consumption) at mcp.sujeeth.org

The server runs as a **self-hosted MCP server on Azure Functions**: the Functions host starts `python mcp_server.py` as a custom handler and forwards every HTTP request to it, so the code is the same FastMCP server you run locally. This hosting option is in **public preview** and requires a Flex Consumption app, a stateless server, and the streamable HTTP transport, which this server already uses.

**Files that matter**

- `host.json` turns the Functions app into a custom handler. The profile `mcp-custom-handler` forwards all paths (so `/mcp` works at the root) and sets `defaultAuthorizationLevel` to `anonymous`, because the service is public. Without that setting, the host requires a function key on every request. `port` must match `MCP_PORT`.
- `.funcignore` keeps local files out of a `func` publish. The GitHub workflow has its own exclusions.
- `.github/workflows/main_sujeethmcp.yml` builds with the dependencies vendored into `.python_packages`, smoke-tests the server, and deploys. The server adds that folder to its import path itself.

**1. Create the Function App**

Portal → Create → Function App → **Flex Consumption**, runtime **Python** (use the same version as `PYTHON_VERSION` in the workflow, currently 3.13), in the same region as the other apps. Then:

- Settings → **Scale and concurrency**: set the **`http`** always-ready count (2 for high availability), the instance memory size (512 MB is enough to try; the server does no heavy work), and a maximum instance count that caps cost.
- If you want zone redundancy like your other apps, turn it on when creating the app. It requires at least 2 always-ready instances.
- Do **not** turn on built-in authentication. It sends visitors to a Microsoft sign-in page, which customers do not have.

**2. App settings** (Settings → Environment variables)

| Setting | Value |
|---|---|
| `WEBSEARCH_FUNCTION_KEY`, `WIKISEARCH_FUNCTION_KEY`, `ONTOLOGY_FUNCTION_KEY` | the three keys |
| `MCP_PORT` | `8000` |

Leave `MCP_ADMIN_TOOLS` unset.

**3. Deploy**

Add the secrets and variable listed at the top of the workflow file and push to `main`. Alternatively, open the Function App → Deployment Center, connect this repository, and let Azure generate the sign-in secrets as it did for your other apps.

**4. Custom domain (CNAME, not forwarding)**

Domain forwarding redirects to the long `azurewebsites.net` address, and POST requests do not survive redirects reliably. Use a custom domain:

1. In the DNS for `sujeeth.org`, add a CNAME record: host `mcp`, value `<your-app>.azurewebsites.net`. Custom domains on Flex Consumption support CNAME records only, which is all a subdomain needs.
2. Add a TXT record: host `asuid.mcp`, value = the app's Custom Domain Verification ID (Function App → Custom domains).
3. Function App → Custom domains → Add custom domain → `mcp.sujeeth.org`.
4. Add a TLS certificate. Free App Service Managed Certificates became generally available on Flex Consumption in September 2026. If the portal does not offer one for your app, upload your own certificate.
5. Turn on HTTPS only.

**5. Verify**

```powershell
Invoke-RestMethod https://mcp.sujeeth.org/healthz        # expect: status ok

$h = @{ "Accept" = "application/json, text/event-stream"; "Content-Type" = "application/json" }
$body = '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
Invoke-WebRequest -Method POST -Uri "https://mcp.sujeeth.org/mcp" -Headers $h -Body $body | Select-Object StatusCode, Content
```

Expect HTTP 200 and the four public tools. A 401 means the host is still requiring a function key, so check `defaultAuthorizationLevel` in `host.json`. A 421 means `MCP_HOST` is `127.0.0.1`.

Local testing of the Functions setup needs Azure Functions Core Tools (`func start`). Running `python mcp_server.py` directly still works for everyday development.

## Operating notes

- **There is no client login, by design.** The service is public. The protections are: admin tools hidden, rate limits, answers limited to ontology-approved domains, excerpt-only output for third-party sites, and the circle-session filter. Backend keys never leave the server.
- **Rate limits are per instance and in memory, and Flex Consumption adds instances under load.** The effective total is the limit times the number of running instances. Behind the Azure front end and the Functions host, the client address comes from the `X-Forwarded-For` header. Check that it looks right in your first test.
- **Hosted AI assistants share addresses, so they get their own bucket.** Claude and ChatGPT call this server from the provider's cloud, not from the user's device, and the Foundry agent calls from the project's data proxy. Every visitor behind one provider arrives from the same few addresses. A per-address limit sized for one person then throttles all of them at once. In a load test it did exactly that: the limit was reached, the Foundry run failed as `tool_user_error`, and nothing in our own logs said why. Callers that are trusted (see `rate_limit.py` and the settings above) count in a separate, higher per-address bucket. Trust changes only that limit. It does not authenticate anyone, and the global limit still counts every request.
- **Foundry does not publish a stable address for its tool calls**, so identify the Foundry project with a key. Set `MCP_TRUSTED_KEY` on this app, then in the Foundry project add the MCP tool with key-based authentication and the same value under the header name in `MCP_TRUSTED_KEY_HEADER`. Foundry keeps the secret in the project connection, so the agent never sees it. OpenAI says its own ranges are best effort and that addresses outside the manifest have appeared before, so watch for `rate_limited bucket=public` lines from OpenAI addresses and add them to `MCP_TRUSTED_RANGES`.
- **Tools run on worker threads.** FastMCP calls a plain `def` tool directly on the event loop, so before this change one instance answered one tool call at a time and `/healthz` stalled behind every search. In a load test of 10 searches a second, requests waited 25 seconds while the server's own timer showed under 1 second per search, and Application Insights showed the app scaling to 5 instances that together completed about 6 a second. Every tool is now wrapped with `in_thread`, and a test fails if one is added without it. Code that calls a tool function directly from a plain thread, as the warm-up does, must use `tool.sync(...)`; calling the wrapper returns a coroutine that never runs. This is also why the Flex Consumption per-instance HTTP concurrency setting (default 4 at 512 MB) only helps now: it lets the platform send an instance several requests at once, which the server can finally work on together.
- **Throttling is logged.** Each throttled address writes one line per minute: `rate_limited bucket=public|trusted|global ip=... limit_per_minute=...`. These lines contain client addresses. Search the log for them first when a tool call fails with no other explanation.
- **Each search can spend money.** Every search calls the websearch app, which embeds the question (see its README). Keep a budget alert on the embedding resource and on the Function Apps.
- **Scaling.** Flex Consumption adds instances as requests arrive, up to the maximum you set. Stateless mode is what makes that safe. The always-ready instances keep the first request from waiting on a cold start.
- **Preview status.** Hosting your own SDK-based MCP server on Azure Functions is in public preview. Check the Azure documentation before relying on it for something with a service-level agreement.
- **Browser-based clients.** The server does not add CORS headers. Clients that connect server to server (hosted AI assistants and developer tools) are unaffected.
- **Logs.** The server's own log records request paths and status codes. Search text travels in the request body, which is not logged.

## Test checklist

Local tests that use admin tools need `MCP_ADMIN_TOOLS=true`. Search results depend on what has been crawled and indexed.

| # | Tool | Input | Expect |
|---|---|---|---|
| 1 | `check_services` (admin) | none | `all_healthy: true` |
| 2 | `search_sujeeth_foundation` | `how can i donate to the sujeeth foundation?` | `status: completed`, results with URLs, the FAQ wiki page with the donation link, `needs_clarification: false` |
| 3 | `search_sujeeth_foundation` | `quantum cryptography` | `out_of_scope: true`, the refusal `message`, no results, `needs_clarification: false` |
| 4 | `get_documents` | `urls`: a url from test 2 | page text, or an excerpt with `excerpt_only: true` for third-party sites |
| 5 | `resolve_ontology` (admin) | `resume tips for students` | matched concepts and approved domains |
| 6 | `get_ontology_context` (admin) | concept `leadership` | relationships |

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Service returned HTTP 401` | A Function key is missing or wrong. Fix the app setting and restart |
| `Service returned HTTP 502` from website search | The backend raised an error. Call its `/api/search` directly to see the message (a 429 inside means embedding quota) |
| `out_of_scope` on a question about the Foundation | The ontology matched no concept. Add aliases for the topic in the ontology repo |
| `needs_clarification` on a clear question | Two unlinked concepts scored within 0.10 of each other. Concepts joined by a predicate whose `search_behavior` effect is `expand` or `boost` (`illustrates`, `supports`, `is_part_of`, `uses` and so on) count as one answer; `suppress` links (`is_distinct_from`) do not. Add a relationship between them, or sharper aliases, in the ontology repo. The links come from the catalog in use, so they change when it does |
| `get_documents` reports an error for a url | The page is not indexed yet, or the `url` was not copied exactly from a result |
| HTTP 401 on every request | The Functions host requires a function key. Set `defaultAuthorizationLevel` to `anonymous` in `host.json` |
| HTTP 421 "Invalid Host header" | The server is bound to `127.0.0.1` behind a custom domain. Use `MCP_HOST=0.0.0.0` |
| Deployed app returns 502 or never becomes healthy | `MCP_PORT` does not match `port` in `host.json`, or the Python version in the workflow does not match the app's runtime |
| HTTP 429 | A rate limit was reached. Wait for the `Retry-After` interval or raise the limit |
| `Unknown tool: check_services` | Admin tools are off. Set `MCP_ADMIN_TOOLS=true` for local testing only |

## Suggested tools

Students can connect some tools themselves (for example YouSpot for researching people before a networking message, or the Foundation's own MCP server). The ontology describes them and MCP offers them when they fit; they never change what is searched.

- **In the ontology.** A tool is a class with `category: "tool"`, a `name`, a `definition`, and a `tool` object: `url` (required), `kind` (`app`, `mcp` or `connector`), `connect` (what the student does to start, in the words the agent should use), `fit_when`, and, for a tool with an MCP server, `mcp_url` and `available_in` (where students can add it, for example the Claude connector directory or ChatGPT). A relationship `tool` `helps_with` `skill` (not `supports`, which already means one concept grounds another) says what it helps with, with an optional `weight` (0 to 1, default 0.5) and `reason` (one line on why it helps).
- **In the plan.** The model returns `tool_intent`: `asked` (the person asked for a tool), `fits` (a practical how-to where a tool is a natural next step) or `none` (including feeling-only questions).
- **In the response.** Unless `tool_intent` is `none`, `suggested_tools` lists up to `MCP_SUGGESTED_TOOLS_MAX` tools that support a matched concept, best weight first. `agent_instructions` tells the agent to offer one only when it fits, as an option, and never as required or as something it ran. For `fits`, the agent answers first and mentions at most one at the end.
