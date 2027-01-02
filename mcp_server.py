from __future__ import annotations

import asyncio
import contextvars
import copy
import functools
import hashlib
import json
import logging
import os
import random
import re
import socket
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

# A deployment package built in CI keeps its dependencies in .python_packages/lib/site-packages.
# The Azure Functions Python worker adds that folder to the path itself, but this server runs as a
# custom handler launched with plain `python`, so add it here before importing third-party packages.
_VENDORED = Path(__file__).resolve().parent / ".python_packages" / "lib" / "site-packages"
if _VENDORED.is_dir() and str(_VENDORED) not in sys.path:
    sys.path.insert(0, str(_VENDORED))

import requests  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.types import CallToolResult, ToolAnnotations  # noqa: E402

from plan_similarity import Embedder, SharedVectors, SimilarPlans, reusable  # noqa: E402
from outcome_log import OutcomeLog, classify as classify_outcome  # noqa: E402
from plan_store import PlanStore  # noqa: E402

# The Azure SDK logs every Table Storage call (about ten lines, at Error level in this host), and a plan-table miss is a normal 404.
logging.getLogger("azure").setLevel(logging.WARNING)
from api_key import ApiKeyMiddleware, parse_api_keys
from mcp_get import McpGetMiddleware
from rate_limit import RateLimitMiddleware, TrustedRanges  # noqa: E402
from rest_api import register_rest_api  # noqa: E402


# ------------------------------------------------------------
# Configuration
# ------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = Path(
    os.getenv("LOCAL_SETTINGS_PATH", str(BASE_DIR / "local.settings.json"))
)


def load_settings():
    if not SETTINGS_PATH.exists():
        return {}
    data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    return data.get("Values", {})


LOCAL = load_settings()


def setting(name, default=""):
    return os.getenv(name) or LOCAL.get(name) or default


WEBSEARCH_URL = setting(
    "WEBSEARCH_URL",
    "https://websearch-h9arcweeftfrd8e0.eastus-01.azurewebsites.net",
).rstrip("/")

WIKISEARCH_URL = setting(
    "WIKISEARCH_URL",
    "https://wikisearch-gmebdbewaec6axdp.eastus-01.azurewebsites.net",
).rstrip("/")

ONTOLOGY_URL = setting(
    "ONTOLOGY_URL",
    "https://ontology-ghgedphdh6eefych.eastus-01.azurewebsites.net",
).rstrip("/")

WEBSEARCH_KEY = setting("WEBSEARCH_FUNCTION_KEY")
WIKISEARCH_KEY = setting("WIKISEARCH_FUNCTION_KEY")
ONTOLOGY_KEY = setting("ONTOLOGY_FUNCTION_KEY")
ONTOLOGY_MODEL_ENDPOINT = setting("MCP_ONTOLOGY_MODEL_ENDPOINT").rstrip("/")
ONTOLOGY_MODEL_API_KEY = setting("MCP_ONTOLOGY_MODEL_API_KEY")
ONTOLOGY_MODEL_NAME = setting("MCP_ONTOLOGY_MODEL_NAME", "gpt-6-luna")
ONTOLOGY_MODEL_TIMEOUT = max(5, int(setting("MCP_ONTOLOGY_MODEL_TIMEOUT_SECONDS", "25") or 25))
ONTOLOGY_REASONING_EFFORT = str(setting("MCP_ONTOLOGY_REASONING_EFFORT", "low") or "low").strip().lower()
if ONTOLOGY_REASONING_EFFORT not in {"low", "medium", "high", "xhigh", "max"}:
    ONTOLOGY_REASONING_EFFORT = "low"
ONTOLOGY_MODEL_MAX_OUTPUT_TOKENS = max(100, int(setting("MCP_ONTOLOGY_MODEL_MAX_OUTPUT_TOKENS", "600") or 600))   # 400 cut some plans off mid-JSON
ONTOLOGY_MODEL_MAX_CONCURRENCY = max(1, int(setting("MCP_ONTOLOGY_MODEL_MAX_CONCURRENCY", "4") or 4))
ONTOLOGY_MODEL_RETRY_ATTEMPTS = max(1, int(setting("MCP_ONTOLOGY_MODEL_RETRY_ATTEMPTS", "3") or 3))
ONTOLOGY_MODEL_RETRY_MAX_WAIT = max(0.25, float(setting("MCP_ONTOLOGY_MODEL_RETRY_MAX_WAIT_SECONDS", "5") or 5))
SUGGESTED_TOOLS_MAX = max(0, int(setting("MCP_SUGGESTED_TOOLS_MAX", "2") or 0))   # tools offered with one answer; 0 turns tool suggestions off
ONTOLOGY_MODEL_CANDIDATE_LIMIT = max(1, int(setting("MCP_ONTOLOGY_MODEL_CANDIDATE_LIMIT", "8") or 8))
ONTOLOGY_MODEL_RELATIONSHIP_LIMIT = max(0, int(setting("MCP_ONTOLOGY_MODEL_RELATIONSHIP_LIMIT", "24") or 24))
ONTOLOGY_MODEL_DEFINITION_MAX_CHARS = max(40, int(setting("MCP_ONTOLOGY_MODEL_DEFINITION_MAX_CHARS", "240") or 240))
# Local resolution: a question the ontology can read with confidence skips the model call (see local_ontology_plan).
LOCAL_RESOLVE = str(setting("MCP_LOCAL_RESOLVE", "true")).strip().lower() in {"1", "true", "yes", "on"}
LOCAL_RESOLVE_MAX_WORDS = max(3, int(setting("MCP_LOCAL_RESOLVE_MAX_WORDS", "25") or 25))
LOCAL_RESOLVE_MAX_RELATED = max(0, int(setting("MCP_LOCAL_RESOLVE_MAX_RELATED", "2") or 0))
_ontology_model_slots = threading.BoundedSemaphore(ONTOLOGY_MODEL_MAX_CONCURRENCY)
_ontology_model_waiting = [0]          # resolutions on this instance waiting for one of the slots above, for the timing line

TIMEOUT = int(setting("MCP_REQUEST_TIMEOUT", "30"))

# Retries of calls to the website search app. A search instance that is still loading its index refuses a request at
# once with HTTP 503 and a Retry-After header (LOCAL_INDEX_FAIL_FAST on that app), so the request can be tried again
# in a moment instead of waiting on a busy instance. Connection errors are retried too. Every attempt together stays
# within MCP_REQUEST_TIMEOUT, so a caller never waits longer than it did without retries.
RETRY_ATTEMPTS = max(1, int(setting("MCP_RETRY_ATTEMPTS", "4") or 4))                 # tries in all, the first included; 1 = no retry
RETRY_SHRINK_QUERIES = str(setting("MCP_RETRY_SHRINK_QUERIES", "true")).lower() not in ("0", "false", "no", "off")   # retry an overloaded search app with one query fewer
RETRY_DEFAULT_WAIT = float(setting("MCP_RETRY_DEFAULT_WAIT_SECONDS", "3") or 3)       # wait when the 503 has no Retry-After
RETRY_MAX_WAIT = float(setting("MCP_RETRY_MAX_WAIT_SECONDS", "8") or 8)               # longest single wait, whatever Retry-After says
# One try of a backend call: at most this long, and never more than what is left of MCP_REQUEST_TIMEOUT. Each try tells the
# backend how long it has (X-Request-Budget-Ms, this less a second), so the search app stops and answers before MCP gives up.
# Match it to the search app's SEARCH_DEADLINE_SECONDS. (MCP_WEBSEARCH_TRY_TIMEOUT_SECONDS is the older name.)
TRY_TIMEOUT = float(setting("MCP_TRY_TIMEOUT_SECONDS", "") or setting("MCP_WEBSEARCH_TRY_TIMEOUT_SECONDS", "20") or 20)
BUDGET_MARGIN = 1.0   # seconds kept back from the budget a backend is told, for the reply to travel back
RETRY_MIN_ATTEMPT = float(setting("MCP_RETRY_MIN_ATTEMPT_SECONDS", "4") or 4)         # a retry is made only if this long is left after the wait

# Search diversity settings.
# SEARCH_RESULT_COUNT: results returned, always exactly this many for an in-scope question (the results contract: pinned,
#   feelings, spotlight and wiki seats when relevant, web for the rest; see assemble_results).
# SEARCH_CANDIDATE_POOL: how many website candidates to request before choosing, so less
#   dominant sources have a chance to appear.
# MAX_RESULTS_PER_DOMAIN: ceiling per source. Results are picked one per source first, then a
#   second per source, and so on, until SEARCH_RESULT_COUNT is reached.
RESULT_COUNT = int(setting("SEARCH_RESULT_COUNT", "6") or 6)
CANDIDATE_POOL = int(setting("SEARCH_CANDIDATE_POOL", "20") or 20)   # the Search App returns at most SEARCH_MAX_LIMIT (20)
MAX_PER_DOMAIN = int(setting("MAX_RESULTS_PER_DOMAIN", "2") or 2)
# A universal search uses three topic queries and may add one feeling query.
MAX_QUERIES = max(4, min(int(setting("SEARCH_MAX_QUERIES", "4") or 4), 5))   # searches one tool call may combine (query + more_queries)
# Topic queries sent to the search apps per search, plus the feeling query when the plan has one. The model's first rewrite
# comes first (it is usually a better search than the visitor's own sentence), then the question, then the other rewrites and
# the agent's more_queries. Each one is a full ranking pass on the search app, so fewer is faster. 0 = everything, as before.
TOPIC_QUERIES = max(0, int(setting("MCP_TOPIC_QUERIES", "1") or 0))
WIKI_POOL = MAX_PER_DOMAIN + 2  # the wiki counts as one source, so it needs only a few candidates
# On Azure (App Service or Azure Functions) listen on all interfaces. Locally, listen on 127.0.0.1.
# As an Azure Functions custom handler the port must match "port" in host.json (8000 here).
HOSTED = bool(
    os.getenv("WEBSITE_SITE_NAME")
    or os.getenv("FUNCTIONS_CUSTOMHANDLER_PORT")
    or os.getenv("FUNCTIONS_EXTENSION_VERSION")
)
MCP_HOST = setting("MCP_HOST", "0.0.0.0" if HOSTED else "127.0.0.1")
MCP_PORT = int(setting(
    "MCP_PORT",
    os.getenv("FUNCTIONS_CUSTOMHANDLER_PORT") or os.getenv("PORT") or os.getenv("WEBSITES_PORT") or "8000",
))


def flag(name, default):
    return str(setting(name, default)).strip().lower() in {"1", "true", "yes", "on"}


# Public-service settings.
ADMIN_TOOLS = flag("MCP_ADMIN_TOOLS", "false")   # diagnostic and ontology tools stay hidden unless enabled
STATELESS = flag("MCP_STATELESS", "true")        # no in-memory sessions, safe behind a load balancer
REST_API = flag("MCP_REST_API", "true")          # also serve every tool as a plain HTTP resource under MCP_REST_PREFIX (rest_api.py)
REST_PREFIX = str(setting("MCP_REST_PREFIX", "/api") or "/api")
PUBLIC_URL = str(setting("MCP_PUBLIC_URL", "https://mcp.sujeeth.org") or "https://mcp.sujeeth.org")  # the "servers" entry in the OpenAPI document
RATE_LIMIT_PER_IP = int(setting("MCP_RATE_LIMIT_PER_IP", "120"))     # requests per minute per client IP, 0 = off
# Tool calls do blocking work (HTTP calls to the search apps), so they run on a pool of worker threads and the
# event loop stays free to accept requests. Without this, one instance answers one tool call at a time.
TOOL_THREADS = max(1, int(setting("MCP_TOOL_THREADS", "32") or 32))
RATE_LIMIT_GLOBAL = int(setting("MCP_RATE_LIMIT_GLOBAL", "600"))     # requests per minute in total, 0 = off

# Hosted AI assistants (Claude, ChatGPT, the Foundry agent) reach this server from a few shared addresses, so
# many visitors arrive as one client. Callers that are trusted as such count in a separate, much higher
# per-address bucket. Trust only changes the per-address limit; the global limit still counts everyone.
# See rate_limit.py for the full rules. "none" turns a list off.
RATE_LIMIT_TRUSTED_PER_IP = int(setting("MCP_RATE_LIMIT_TRUSTED_PER_IP", "1200"))  # per minute per trusted address, 0 = off
TRUSTED_RANGES = [] if setting("MCP_TRUSTED_RANGES", "160.79.104.0/21").strip().lower() == "none" else [
    x.strip() for x in setting("MCP_TRUSTED_RANGES", "160.79.104.0/21").split(",") if x.strip()
]  # default: Anthropic's published outbound range
TRUSTED_RANGE_URLS = [] if setting("MCP_TRUSTED_RANGE_URLS", "https://openai.com/chatgpt-connectors.json").strip().lower() == "none" else [
    x.strip() for x in setting("MCP_TRUSTED_RANGE_URLS", "https://openai.com/chatgpt-connectors.json").split(",") if x.strip()
]  # default: OpenAI's ChatGPT connectors manifest
TRUSTED_REFRESH_SECONDS = int(setting("MCP_TRUSTED_REFRESH_SECONDS", "86400"))
TRUSTED_KEY = setting("MCP_TRUSTED_KEY")                      # shared secret the Foundry project sends; empty = off
TRUSTED_KEY_HEADER = setting("MCP_TRUSTED_KEY_HEADER", "x-mcp-client-key")
API_KEYS = parse_api_keys(setting("MCP_API_KEYS"))              # name:key pairs a caller may send in x-api-key; empty = off
TRUSTED_USER_AGENTS = setting("MCP_TRUSTED_USER_AGENTS")      # optional regex; a User-Agent can be faked

# Search tools return excerpts. The chat agent reads full pages separately with get_documents only
# when it needs more. SEARCH_VERBOSE_ONTOLOGY adds per-concept match details and a second domain
# list to each response (about 600 tokens).
VERBOSE_ONTOLOGY = flag("SEARCH_VERBOSE_ONTOLOGY", "false")
# SEARCH_TIMINGS=true adds a timings_ms block to each combined search response. The timings are
# always written to the log, so you can read them in Application Insights without the flag.
TIMINGS = flag("SEARCH_TIMINGS", "false")
# Most pages one get_documents call will read (they are read in parallel).
# The agent is told to read this many pages per question, so the tool and the instructions agree.
MAX_BATCH_DOCUMENTS = max(1, int(setting("MAX_BATCH_DOCUMENTS", "2") or 2))
# The most text one page read returns (the search apps' own limit). A read with no max_chars
# gets DOCUMENT_DEFAULT_CHARS, enough for nearly every Foundation page in one read.
DOCUMENT_MAX_CHARS = 20000
DOCUMENT_DEFAULT_CHARS = max(500, min(int(setting("DOCUMENT_DEFAULT_CHARS", "12000") or 12000), DOCUMENT_MAX_CHARS))
# Pages read through get_documents are kept in memory so a repeat read does not
# call the search apps again. DOCUMENT_CACHE_SECONDS=0 turns this off. A page changed on the
# site can show its old text for up to this long (a wiki page for up to this long plus the
# wiki app's own 15 minutes). Each entry is one page, at most about 12 to 24 KB.
DOCUMENT_CACHE_SECONDS = max(0, int(setting("DOCUMENT_CACHE_SECONDS", "900") or 0))
DOCUMENT_CACHE_MAX = max(10, int(setting("DOCUMENT_CACHE_MAX_ENTRIES", "300") or 300))

# Finished search answers are kept in memory by query, so a repeat of a common question ("what is Career Circles")
# skips the search apps. SEARCH_CACHE_SECONDS=0 turns this off. Only complete answers are kept (never a partial one
# after a service error). Each instance keeps its own copy, and a changed page shows up within this time.
SEARCH_CACHE_SECONDS = max(0, int(setting("SEARCH_CACHE_SECONDS", "3600") or 0))
SEARCH_CACHE_MAX = max(10, int(setting("SEARCH_CACHE_MAX_ENTRIES", "2000") or 2000))

# The wiki is the Foundation's own content and is searched for every question the ontology recognizes as being about the
# Foundation, whatever domains it approved: a concept with no approved domain ("week") used to leave the wiki out and the
# answer empty. The wiki search runs alongside the website search either way, so this costs no time. A question that matches
# no concept at all is still out of scope and returns nothing. WIKI_NEEDS_FOUNDATION_DOMAIN=true brings back the gate: the
# wiki is used only when the ontology approved sujeeth.org (it kept a partner FAQ out of a resume question that resolved to
# tealhq.com, at the cost of empty answers for concepts without a domain).
WIKI_NEEDS_FOUNDATION_DOMAIN = flag("WIKI_NEEDS_FOUNDATION_DOMAIN", "false")

# What the model reads. Every search result is read by the model on the next step, so extra bytes are extra seconds.
# SLIM_RESULTS drops the per-result fields the model does not use (score, concept list, chunk id, empty flags).
# REPLY_FORMAT is how the reply travels. "structured" (default) sends only the structuredContent copy, with no text block;
# it measured about half a second faster than "text", which sends one JSON text block. "both" is FastMCP's default, which sends the same JSON twice and the
# agent reads both. The MCP spec says a structured reply should also carry a text copy for older clients, so check
# the agent still answers properly before leaving "structured" on. It is separate from SLIM_RESULTS so each can be
# switched back alone.
SLIM_RESULTS = flag("SLIM_RESULTS", "true")
REPLY_FORMAT = str(setting("REPLY_FORMAT", "structured") or "structured").strip().lower()
if REPLY_FORMAT not in {"text", "structured", "both"}:
    REPLY_FORMAT = "structured"

# Warm-up. Shortly after the server starts, and then every WARMUP_INTERVAL_SECONDS, a background
# thread runs the common questions below and reads the Foundation's own pages they find, so the
# page cache is filled before a user asks. It also keeps the search apps awake and rebuilds the
# wiki app's own cache (a 20 second job) in the background instead of during a user's request.
# WARMUP_QUERIES is separated by semicolons. WARMUP_INTERVAL_SECONDS=0 warms once at start only.
# Keep the interval shorter than DOCUMENT_CACHE_SECONDS, or pages expire between refreshes.
WARMUP_ENABLED = flag("WARMUP_ENABLED", "true")
WARMUP_QUERIES = [
    q.strip()
    for q in str(setting(
        "WARMUP_QUERIES",
        "Week 1 agenda; Week 2 agenda; Week 3 agenda; Week 4 agenda; Week 5 agenda; "
        "Week 6 agenda; how Career Circles work; become a mentor volunteer; mentor FAQ; "
        "Career Circle six-week mentorship program; Career Circles six-week mentorship program",
    )).replace("\n", ";").split(";")
    if q.strip()
]
WARMUP_PAGES_PER_QUERY = max(1, int(setting("WARMUP_PAGES_PER_QUERY", "2") or 2))
WARMUP_INTERVAL_SECONDS = max(0, int(setting("WARMUP_INTERVAL_SECONDS", "300") or 0))
WARMUP_DELAY_SECONDS = max(0, int(setting("WARMUP_DELAY_SECONDS", "10") or 0))

# Wiki pages that hold recorded circle sessions (recording links, transcript summaries)
# are not served to AI clients. Override with WIKI_EXCLUDE_TITLE_PATTERN.
WIKI_EXCLUDE = re.compile(
    setting(
        "WIKI_EXCLUDE_TITLE_PATTERN",
        r"\b(spring|summer|fall|winter)\s+20\d{2}\b.*\bcircle\b",
    ),
    re.IGNORECASE,
)

http = requests.Session()
http.headers.update({"Accept": "application/json"})
_adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=max(10, TOOL_THREADS * 2))
http.mount("https://", _adapter)
http.mount("http://", _adapter)

_tool_pool = ThreadPoolExecutor(max_workers=TOOL_THREADS, thread_name_prefix="mcp-tool")
_tool_state = {"in_flight": 0, "peak_in_flight": 0}   # tool calls running or waiting for a thread, and the most seen at once
_tool_lock = threading.Lock()


_PROCESS_STARTED = time.time()


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None


def _rss_mb():
    """Resident memory of this process in MB (Linux only; None elsewhere)."""
    try:
        return round(int((_read("/proc/self/statm") or "").split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
    except Exception:
        return None


def _cgroup():
    """The container's CPU limit (cores), memory limit (MB) and total time its CPU was throttled, from cgroup v2 or v1.
    A value the platform does not expose is None, so an unknown limit never reads as 'no limit'."""
    out = {"cpu_limit_cores": None, "mem_limit_mb": None, "cpu_throttled_seconds": None}
    try:
        quota = _read("/sys/fs/cgroup/cpu.max")                       # v2: "max 100000" or "200000 100000"
        if quota:
            part = quota.split()
            if len(part) == 2 and part[0] != "max":
                out["cpu_limit_cores"] = round(int(part[0]) / int(part[1]), 2)
        else:                                                         # v1
            q, p = _read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), _read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
            if q and p and int(q) > 0:
                out["cpu_limit_cores"] = round(int(q) / int(p), 2)
        mem = _read("/sys/fs/cgroup/memory.max") or _read("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        if mem and mem.isdigit() and int(mem) < (1 << 50):
            out["mem_limit_mb"] = round(int(mem) / 1048576)
        stat = _read("/sys/fs/cgroup/cpu.stat") or _read("/sys/fs/cgroup/cpu/cpu.stat")
        if stat:
            vals = dict(line.split()[:2] for line in stat.splitlines() if len(line.split()) >= 2)
            if "throttled_usec" in vals:
                out["cpu_throttled_seconds"] = round(int(vals["throttled_usec"]) / 1e6, 2)
            elif "throttled_time" in vals:
                out["cpu_throttled_seconds"] = round(int(vals["throttled_time"]) / 1e9, 2)
    except Exception:
        pass
    return out


def process_info():
    """Who is answering, how long it has run, and how much memory and CPU it uses, so a restart shows as a new pid or a
    drop in uptime and a busy instance shows as CPU time climbing faster than the clock."""
    return {
        "pid": os.getpid(),
        "instance": os.getenv("WEBSITE_INSTANCE_ID") or socket.gethostname(),
        "started_at": datetime.fromtimestamp(_PROCESS_STARTED, timezone.utc).isoformat(),
        "uptime_seconds": int(time.time() - _PROCESS_STARTED),
        "rss_mb": _rss_mb(),
        "cpu_seconds": round(time.process_time(), 2),   # CPU time used by every thread of this process since it started
        "cpu_count": os.cpu_count(),
        **_cgroup(),
    }


def in_thread(fn):
    """Run a blocking tool function on the worker pool.

    FastMCP calls a plain `def` tool directly on the event loop, so a search that waits on the search apps
    stops the whole process from accepting or answering anything else (including /healthz) until it ends.
    The wrapper is async, so FastMCP awaits it, and keeps the name, docstring and signature FastMCP reads.
    Code that is not running on the event loop and wants the result directly (the warm-up thread) must call
    the plain function as `tool.sync(...)`. Calling the wrapper itself returns a coroutine that never runs.
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        loop = asyncio.get_running_loop()
        with _tool_lock:
            _tool_state["in_flight"] += 1
            _tool_state["peak_in_flight"] = max(_tool_state["peak_in_flight"], _tool_state["in_flight"])
        try:
            result = await loop.run_in_executor(_tool_pool, functools.partial(fn, *args, **kwargs))
            if REPLY_FORMAT == "structured" and isinstance(result, dict):
                return CallToolResult(content=[], structuredContent=result)  # no text block, only the structured copy
            return result
        finally:
            with _tool_lock:
                _tool_state["in_flight"] -= 1

    wrapper.sync = fn
    return wrapper


def auth(key):
    return {"x-functions-key": key} if key else {}


def _get_json_raw(url, key="", params=None):
    response = http.get(
        url,
        headers=auth(key),
        params=params,
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, dict) else {"data": data}


_budget_ms = contextvars.ContextVar("budget_ms", default=None)   # set by post_json_with_retry for the try in progress


def _post_json_raw(url, payload, key="", timeout=None):
    budget = _budget_ms.get()
    response = http.post(
        url,
        headers={
            **auth(key),
            "Content-Type": "application/json",
            **({"X-Request-Budget-Ms": str(budget)} if budget is not None else {}),
        },
        json=payload,
        timeout=TIMEOUT if timeout is None else timeout,
    )
    response.raise_for_status()
    data = response.json()
    data = data if isinstance(data, dict) else {"data": data}
    stages = getattr(response, "headers", {}).get("X-Stage-Ms") if hasattr(response, "headers") else None
    if stages and url.endswith("/api/search"):
        try:
            data["_stage_ms"] = json.loads(stages)   # the search app's own breakdown, for the timings log line
        except ValueError:
            pass
    return data


_downstream = {}   # service -> {"calls", "errors", "recent": [(finished at, seconds)]}
_downstream_lock = threading.Lock()


def _service_of(url):
    for name, base in (("websearch", WEBSEARCH_URL), ("wikisearch", WIKISEARCH_URL), ("ontology", ONTOLOGY_URL)):
        if base and str(url).startswith(base):
            return name
    return "other"


def _note_call(url, seconds, failed):
    with _downstream_lock:
        entry = _downstream.setdefault(_service_of(url), {"calls": 0, "errors": 0, "retries": 0, "recent": deque(maxlen=3000)})
        entry["calls"] += 1
        entry["errors"] += 1 if failed else 0
        entry["recent"].append((time.time(), seconds))


def _note_retry(url):
    with _downstream_lock:
        entry = _downstream.setdefault(_service_of(url), {"calls": 0, "errors": 0, "retries": 0, "recent": deque(maxlen=3000)})
        entry["retries"] += 1


def downstream_stats():
    """Per backend app: calls, errors, and over the last minute the call count, median and p95 time, and the seconds this app
    spent waiting on it (divide by 60 for the average number of calls in progress)."""
    now, out = time.time(), {}
    with _downstream_lock:
        snapshot = {k: (v["calls"], v["errors"], v.get("retries", 0), list(v["recent"])) for k, v in _downstream.items()}
    for name, (calls, errors, retries, recent) in snapshot.items():
        last = sorted(d for t, d in recent if now - t <= 60)
        pick = lambda q: round(1000 * last[min(len(last) - 1, int(q * len(last)))]) if last else None
        out[name] = {"calls": calls, "errors": errors, "retries": retries, "last_minute_calls": len(last), "p50_ms": pick(0.5),
                     "p95_ms": pick(0.95), "waited_seconds_last_minute": round(sum(last), 1)}
    return out


def get_json(url, key="", params=None):
    began, failed = time.perf_counter(), True
    try:
        data = _get_json_raw(url, key, params)
        failed = False
        return data
    finally:
        _note_call(url, time.perf_counter() - began, failed)


def post_json(url, payload, key="", timeout=None):
    began, failed = time.perf_counter(), True
    try:
        data = _post_json_raw(url, payload, key, timeout)
        failed = False
        return data
    finally:
        _note_call(url, time.perf_counter() - began, failed)


# -- retries ------------------------------------------------------------------------------------------------------
_clock = time.monotonic   # the two clocks the retry uses; tests replace them
_sleep = time.sleep


def _jitter():
    """A little random wait on top of each retry, so callers refused together do not all come back together."""
    return random.uniform(0, 0.5)


def _retry_after_seconds(response):
    """The seconds a 503 asks us to wait (Retry-After as a number), or the default when it is missing or unusable."""
    raw = response.headers.get("Retry-After") if response is not None else None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return RETRY_DEFAULT_WAIT
    return seconds if seconds >= 0 else RETRY_DEFAULT_WAIT


def _retry_wait(exc):
    """Seconds to wait before trying again, or None when this failure is not worth another try.

    Retried: HTTP 503 (the backend is still loading, or refused because it was busy or out of time) and connection errors,
    which never reached it. Not retried: a read timeout, since the backend got the request and may still be working on it (a
    second copy only adds to its load), and any other HTTP status, which a second try would not change."""
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        if response is not None and response.status_code == 503:
            return min(_retry_after_seconds(response), RETRY_MAX_WAIT)
        return None
    if isinstance(exc, requests.ConnectionError):   # includes ConnectTimeout: the request never arrived
        return min(RETRY_DEFAULT_WAIT, RETRY_MAX_WAIT)
    return None


def _unavailable(exc):
    """True for a failure that means the backend could not answer now (503, unreachable, or out of time): the cases where an
    answer stored for a similar question is worth more than an error."""
    return _retry_wait(exc) is not None or isinstance(exc, requests.Timeout)


def _overloaded(exc):
    """True when the search app refused because it was busy or out of time, as opposed to still loading its index: a lighter
    request helps the first, and changes nothing for the second."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 503:
        try:
            return (exc.response.json() or {}).get("stage") in ("search_queue_timeout", "search_deadline")
        except Exception:
            return False
    return False


def _one_fewer_query(payload):
    """The payload with its last extra query dropped (never below one query), or the same payload when it has no more to
    drop. The queries run in order: the question, the topic wordings, then the feeling query, so the feeling goes first."""
    queries = payload.get("queries") if isinstance(payload, dict) else None
    if not isinstance(queries, list) or len(queries) <= 1:
        return payload
    return {**payload, "queries": queries[:-1]}


def _why(exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def post_json_with_retry(url, payload, key="", attempts=None, on_failure=None):
    """post_json, tried again when the search app is still loading or briefly unreachable.

    All tries together take at most MCP_REQUEST_TIMEOUT seconds: each try is given only the time that is left, and a
    retry is made only if at least MCP_RETRY_MIN_ATTEMPT_SECONDS would remain after the wait. The last failure is
    raised as before, so callers handle it exactly as they did without retries. Every try is counted in the downstream
    numbers, and each retry also in "retries".

    on_failure(attempt, exc), when given, is asked after each failure that a retry could cure (busy, loading, unreachable): a
    value it returns is used as the answer, so the search app is not called again. None means carry on with the retry.
    Each try lasts at most MCP_TRY_TIMEOUT_SECONDS and tells the backend its budget (X-Request-Budget-Ms)."""
    attempts = RETRY_ATTEMPTS if attempts is None else max(1, int(attempts))
    deadline = _clock() + TIMEOUT
    attempt = 0
    first = len(payload["queries"]) if isinstance(payload, dict) and isinstance(payload.get("queries"), list) else None
    while True:
        attempt += 1
        try:
            this_try = max(1.0, min(TRY_TIMEOUT, float(TIMEOUT), deadline - _clock()))
            token = _budget_ms.set(int(max(0.0, this_try - BUDGET_MARGIN) * 1000))
            try:
                data = post_json(url, payload, key, timeout=this_try)
            finally:
                _budget_ms.reset(token)
            if first and isinstance(data, dict) and len(payload["queries"]) < first:
                data["queries_sent"] = len(payload["queries"])   # a retry shrank the request: say so
            return data
        except Exception as exc:
            if on_failure is not None and _unavailable(exc):
                try:
                    stand_in = on_failure(attempt, exc)
                except Exception:
                    stand_in = None   # a fallback must never make the failure worse
                if stand_in is not None:
                    return stand_in
            wait = _retry_wait(exc) if attempt < attempts else None
            if wait is None:
                raise
            wait += _jitter()
            if deadline - _clock() - wait < RETRY_MIN_ATTEMPT:
                raise
            _note_retry(url)
            if RETRY_SHRINK_QUERIES and _overloaded(exc):
                payload = _one_fewer_query(payload)
            sent = len(payload["queries"]) if isinstance(payload, dict) and isinstance(payload.get("queries"), list) else None
            print(f"retry service={_service_of(url)} attempt={attempt} reason={_why(exc)} wait_s={wait:.1f}"
                  + (f" queries={sent}" if sent else ""), file=sys.stderr, flush=True)
            _sleep(wait)


def error_result(exc):
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else "unknown"
        return {"error": f"Service returned HTTP {status}."}
    if isinstance(exc, requests.Timeout):
        return {"error": "Service request timed out."}
    if isinstance(exc, requests.RequestException):
        return {"error": f"Could not reach service ({type(exc).__name__})."}
    return {"error": f"{type(exc).__name__}: {exc}"}


def normalize_results(payload, source):
    results = []
    for item in payload.get("results", []) or []:
        if not isinstance(item, dict):
            continue
        results.append({
            "title": item.get("title") or item.get("name") or "Untitled",
            "url": item.get("url") or item.get("link"),
            "snippet": item.get("snippet") or item.get("text") or "",
            "source": item.get("source") or source,
            "score": item.get("score"),
            "domain": item.get("domain"),
            "concepts": item.get("concepts"),
            "chunk_id": item.get("chunk_id"),
            "best_bet": bool(item.get("best_bet")),
            "spotlight": bool(item.get("spotlight")),
            # The queries the search apps found the item for (set when a request carried more than one query).
            "for_query": item.get("for_query"),
            "for_queries": item.get("for_queries") if isinstance(item.get("for_queries"), list) else None,
        })
    return results


def slim_results(results):
    """Drop the per-result fields the model does not use. Run after everything that needs them (best-bet ordering,
    full-document reads)."""
    if not SLIM_RESULTS:
        return results
    for item in results:
        for key in ("score", "concepts", "chunk_id"):
            item.pop(key, None)
        for key in ("best_bet", "spotlight", "quick_link", "domain"):
            if not item.get(key):
                item.pop(key, None)
    return results


def strip_internal(results):
    """Remove keys that only the server uses from results before they are returned."""
    for item in results:
        item.pop("for_query", None)
        item.pop("for_queries", None)
    return results


def drop_excluded_wiki(items):
    return [
        x for x in items
        if not WIKI_EXCLUDE.search(str(x.get("title") or ""))
        and not WIKI_EXCLUDE.search(str(x.get("url") or "").replace("-", " ").replace("%3A", " "))
    ]


def page_identity(item):
    """One key for a page however it was reached: no scheme, no leading www., no fragment, no trailing slash, lower case.
    https://www.sujeeth.org/circle/ and http://sujeeth.org/circle#top are the same page. Falls back to the title."""
    url = str(item.get("url") or "").strip().split("#", 1)[0]
    url = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", url)
    host, slash, rest = url.partition("/")
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return (host + slash + rest).rstrip("/").lower() or str(item.get("title") or "").strip().lower()


def merge_sources(wiki_items, website_items):
    """Alternate wiki and website results, wiki first, so neither source crowds out the other."""
    merged = []
    for index in range(max(len(wiki_items), len(website_items))):
        if index < len(wiki_items):
            merged.append(wiki_items[index])
        if index < len(website_items):
            merged.append(website_items[index])
    return merged


def domain_key(item):
    """The source an item counts against. The wiki is one source; sujeeth.org subdomains are one."""
    if item.get("source") == "wiki":
        return "wiki"
    host = str(item.get("domain") or "").strip().lower()
    if not host:
        host = (urlparse(str(item.get("url") or "")).hostname or "").lower()
    host = host.removeprefix("www.")
    if host == "sujeeth.org" or host.endswith(".sujeeth.org"):
        return "sujeeth.org"
    return host or "unknown"


def select_diverse(candidates, count, max_per_domain):
    """Round-robin across sources. Round 1 takes each source's best result (sources ordered by
    where their best result ranks), round 2 takes each source's second, up to max_per_domain,
    stopping at count."""
    by_domain = {}
    for item in candidates:
        by_domain.setdefault(domain_key(item), []).append(item)
    picked = []
    for round_n in range(max(1, max_per_domain)):
        for docs in by_domain.values():
            if round_n < len(docs):
                picked.append(docs[round_n])
                if len(picked) >= count:
                    return picked
    return picked


# ---- The results contract -------------------------------------------------------------------------------------------
# A search returns exactly `limit` results (SEARCH_RESULT_COUNT, 6 by default) for an in-scope question. Seats are filled in
# this order, each only when relevant, and every one is an excerpt:
#   pinned     a quick link from the ontology whose concepts the question named directly, else the top best bet
#   feelings   the top hit of the feeling query
#   spotlight  the top spotlight story
#   wiki       the top wiki page: the overview, or a specific page when it fits the question better (wikisearch orders them)
#   web        everything else, picked across sources, at most MAX_PER_DOMAIN from any one
# A seat with no candidate goes to web, so the count holds. The spec is claude/results-contract-spec.md in the project.
CONTRACT_VERSION = 1
SLOT_ORDER = ("pinned", "feelings", "spotlight", "wiki", "web")
_DIRECT_MATCH_SOURCES = ("azure_model", "ontology_local")


def direct_concepts(resolution):
    """The concepts the question itself matched: not the related concepts or feelings frameworks added to the search."""
    matches = (resolution or {}).get("concept_matches") or []
    direct = [m["concept_id"] for m in matches
              if isinstance(m, dict) and m.get("concept_id") and m.get("source") in _DIRECT_MATCH_SOURCES]
    if matches:
        return list(dict.fromkeys(direct))
    return [c for c in ((resolution or {}).get("matched_concepts") or []) if isinstance(c, str)]


_pin_cache = {}   # id(catalog) -> (catalog, [(frozenset of concept ids, link)]); only the newest catalog is kept


def pin_index(catalog):
    """The ontology's quick links as (concept set, link), most concepts first, built once per catalog."""
    if not isinstance(catalog, dict):
        return []
    held = _pin_cache.get(id(catalog))
    if held is not None and held[0] is catalog:
        return held[1]
    rows = []
    for link in catalog.get("quick_links") or []:
        if not isinstance(link, dict) or not link.get("url") or not link.get("title"):
            continue
        concepts = frozenset(str(c) for c in link.get("concepts") or [] if c)
        if concepts:
            rows.append((concepts, link))
    rows.sort(key=lambda row: -len(row[0]))   # the stable sort keeps the ontology's order among equals
    _pin_cache.clear()
    _pin_cache[id(catalog)] = (catalog, rows)
    return rows


def quick_link_for(concept_ids, catalog):
    """The quick link every one of whose concepts is in concept_ids, or None. "week 3" and "slides" together pin the
    Week 3 slides; "week 3" alone, or "slides" alone, does not."""
    named = set(concept_ids or [])
    for concepts, link in pin_index(catalog):
        if concepts <= named:
            return link
    return None


def quick_link_result(link):
    """A quick link as a result item."""
    return {"title": link["title"], "url": link["url"], "snippet": str(link.get("description") or ""),
            "source": "quick_link", "score": None, "domain": (urlparse(str(link["url"])).hostname or "").lower() or None,
            "concepts": list(link.get("concepts") or []), "chunk_id": None, "best_bet": False, "spotlight": False,
            "quick_link": True}


def with_quick_link(items, resolution):
    """The items with the matching quick link first, for the single-source tools. The combined search seats it itself."""
    link = quick_link_for(direct_concepts(resolution), ontology_catalog())
    if link is None:
        return items
    pin = {**quick_link_result(link), "slot": "pinned"}
    return [pin] + [x for x in items if page_identity(x) != page_identity(pin)]


def _for_queries(item):
    """The queries an item was found for, as the search apps tagged it."""
    found = item.get("for_queries") or [item.get("for_query")]
    return [" ".join(str(q).casefold().split()) for q in found if q]


def assemble_results(wiki_items, website_items, resolution, catalog, limit):
    """The results contract. Returns (results, slots): `limit` results in seat order, each carrying its slot and rank,
    and a count of how many seats each slot took."""
    results, used = [], set()

    def fresh(items):
        return [x for x in items if page_identity(x) and page_identity(x) not in used]

    def seat(item, slot):
        if len(results) >= limit or not page_identity(item) or page_identity(item) in used:
            return False
        used.add(page_identity(item))
        results.append({**item, "slot": slot})
        return True

    link = quick_link_for(direct_concepts(resolution), catalog)
    if link is not None:
        seat(quick_link_result(link), "pinned")
    else:
        bet = next((x for x in fresh(website_items) if x.get("best_bet")), None)
        if bet is not None:
            seat(bet, "pinned")

    feeling = (resolution.get("query_plan") or {}).get("feeling_query") if isinstance(resolution, dict) else None
    feeling_key = " ".join(feeling.casefold().split()) if isinstance(feeling, str) and feeling.strip() else None
    if feeling_key:
        # Website first, then the wiki. For a single seat, alternating wiki first gave it to the wiki whenever both had
        # a hit, and the wiki's keyword ranking lifts an overview that links to many loosely matching pages above a page
        # about the feeling ("managing nervousness before a job interview" seated the Foundation Overview). The website
        # search ranks the phrase by meaning; the wiki fills the seat when the website has nothing for it.
        found = ([x for x in fresh(website_items) if feeling_key in _for_queries(x)]
                 + [x for x in fresh(wiki_items) if feeling_key in _for_queries(x)])
        if found:
            seat(found[0], "feelings")

    spotlight = next((x for x in fresh(website_items) if x.get("spotlight")), None)
    if spotlight is not None:
        seat(spotlight, "spotlight")

    # The wiki seat answers the question itself, so a page found only for the feeling query comes second.
    wiki_pool = fresh(wiki_items)
    own = [x for x in wiki_pool if not feeling_key or _for_queries(x) != [feeling_key]]
    if own or wiki_pool:
        seat((own or wiki_pool)[0], "wiki")

    web = select_diverse(fresh(website_items), max(0, limit - len(results)), MAX_PER_DOMAIN)
    for item in web:
        seat(item, "web")
    # Short on web: leftover wiki pages stand in first, then the per-source cap gives way, so the count holds.
    for item in fresh(wiki_items) + fresh(website_items):
        if len(results) >= limit:
            break
        seat(item, "web")

    slots = {name: sum(1 for x in results if x["slot"] == name) for name in SLOT_ORDER}
    rank = {name: i for i, name in enumerate(SLOT_ORDER)}
    results.sort(key=lambda x: rank[x["slot"]])   # stable: the order within a slot is the seat order above
    for position, item in enumerate(results, 1):
        item["rank"] = position
    return results, slots


def resolution_summary(data):
    summary = {
        "status": data.get("status"),
        "ontology_version": data.get("ontology_version"),
        "matched_concepts": data.get("matched_concepts", []),
        "domains": data.get("domains", []),
        "message": data.get("message"),
    }
    route = data.get("feelings_route")
    if route:
        # Framework guardrails and the degraded flag come from the Feelings API; the agent needs them to respond safely.
        summary["feelings_route"] = route
    if VERBOSE_ONTOLOGY:
        summary["concept_matches"] = data.get("concept_matches", [])
        summary["query_plan"] = data.get("query_plan", {})
    return summary


# Concepts the ontology links so that one is part of the other's answer (for example Resume Resource illustrates
# Week 3, or networking supports referral) are one answer, not two competing readings. Each predicate in the public
# ontology file says what it does to a search: "expand" and "boost" predicates link concepts that answer together;
# "suppress" predicates (is_distinct_from, precedes) keep concepts apart, so a tie between them is still asked about.
# The pairs come from the catalog in use (linked_concept_pairs), so they follow an ontology change as soon as the catalog
# does. With no catalog the set is empty and the close-match question is asked as before.
MCP_ONTOLOGY_JSON_URL = setting(
    "MCP_ONTOLOGY_URL", "https://raw.githubusercontent.com/SujeethFoundation/ontology/main/ontology/ontology.json"
)
# The slim catalog from the ontology app is the first choice: about a quarter of the file, with the edge defaults
# already applied, the same view chat and websearch read. The raw file is the fallback, and the only source when
# MCP_ONTOLOGY_URL is set on purpose.
ONTOLOGY_CATALOG_URL = f"{ONTOLOGY_URL}/api/ontology/catalog"
ONTOLOGY_CATALOG_ENABLED = not setting("MCP_ONTOLOGY_URL") and setting("MCP_ONTOLOGY_CATALOG", "true").lower() not in ("0", "false", "no")


FEELINGS_EDGE_RETRIEVAL = {"general_search_expand": False, "search_expansion": "feelings_api_only"}


def expand_feelings_edges(data):
    """Catalog version 2 sends the Feelings-API-only edges as [subject, object] pairs (feelings_api_edges) with their
    intent vocabulary (feeling_intents), instead of as full relationships, which were a third of the catalog. This
    puts them back as illustrates edges carrying the feelings-only flags, so every reader sees what it saw before:
    generic expansion skips them, linked pairs still count them. A catalog without the field (version 1, or the raw
    file) is returned unchanged."""
    pairs = data.get("feelings_api_edges")
    if not isinstance(pairs, list):
        return data
    restored = [{"id": f"{s}_illustrates_{o}", "subject": s, "predicate": "illustrates", "object": o,
                 "retrieval": dict(FEELINGS_EDGE_RETRIEVAL)}
                for pair in pairs if isinstance(pair, (list, tuple)) and len(pair) == 2
                for s, o in [pair] if isinstance(s, str) and isinstance(o, str)]
    relationships = [r for r in data.get("relationships") or [] if isinstance(r, dict)]
    return {**data, "relationships": relationships + restored}


def feeling_intents(catalog):
    """The intent tags a feeling question may carry: catalog v2 lists them; older catalogs carry them on the edges."""
    listed = catalog.get("feeling_intents")
    if isinstance(listed, list):
        return {str(tag) for tag in listed if isinstance(tag, str)}
    return {str(tag) for rel in catalog.get("relationships", []) if isinstance(rel, dict)
            for tag in ((rel.get("retrieval") or {}).get("intent_tags") or []) if isinstance(tag, str)}


NOT_MODIFIED = object()   # fetch_ontology_json's answer when the catalog matches the ETag we hold


def fetch_ontology_json(timeout, etag=None):
    """The ontology as a dict: the slim catalog from the ontology app, else the raw file. Raises when neither answers
    with an ontology (a dict with a list of classes), so a bad answer never replaces a good catalog.

    With etag (the catalog's ETag from the last load), the catalog request is conditional: the ontology app answers 304
    with no body when nothing in the catalog changed, and this returns NOT_MODIFIED. A catalog's own ETag is kept in
    its "_etag" field."""
    sources = []
    if ONTOLOGY_CATALOG_ENABLED:
        headers = {"x-functions-key": ONTOLOGY_KEY} if ONTOLOGY_KEY else {}
        if etag:
            headers = {**headers, "If-None-Match": etag}
        sources.append((ONTOLOGY_CATALOG_URL, headers))
    sources.append((MCP_ONTOLOGY_JSON_URL, {}))
    error = None
    for url, headers in sources:
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
            if etag and url == ONTOLOGY_CATALOG_URL and getattr(response, "status_code", 200) == 304:
                return NOT_MODIFIED
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and isinstance(data.get("classes"), list):
                data = expand_feelings_edges(data)
                tag = (getattr(response, "headers", None) or {}).get("ETag") if url == ONTOLOGY_CATALOG_URL else None
                return {**data, "_etag": tag} if isinstance(tag, str) and tag else data
            error = ValueError("not an ontology")
        except Exception as exc:
            error = exc
    raise error or RuntimeError("no ontology source")


LINKING_EFFECTS = {"expand", "boost"}
_linked_pairs: set | None = None   # the pairs of _linked_pairs_catalog
_linked_pairs_catalog: dict | None = None


def pairs_from_ontology(data: dict) -> set:
    """Concept pairs linked by a predicate whose search_behavior effect is expand or boost. A relationship can carry its
    own search_behavior to override its predicate, or {"enabled": false} to opt out. A predicate with no search_behavior
    (an older ontology file) counts only if it is "illustrates", which is what this check used before predicates had
    effects."""
    predicates = data.get("predicates") or []
    if isinstance(predicates, dict):
        predicates = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in predicates.items()]
    behaviors = {str(p["id"]).lower(): p.get("search_behavior") for p in predicates if isinstance(p, dict) and p.get("id")}
    pairs = set()
    for rel in data.get("relationships", []):
        name = str(rel.get("predicate", "")).lower()
        spec = rel["search_behavior"] if "search_behavior" in rel else behaviors.get(name)
        if isinstance(spec, dict):
            linked = spec.get("enabled") is not False and str(spec.get("effect") or "").lower() in LINKING_EFFECTS
            if spec.get("enabled") is not False and not spec.get("effect"):
                linked = name == "illustrates"
        else:
            linked = name == "illustrates" and spec is None and "search_behavior" not in rel
        if linked and rel.get("subject") and rel.get("object"):
            pairs.add(frozenset((rel["subject"], rel["object"])))
    return pairs


def linked_concept_pairs():
    """The linked concept pairs of the catalog in use. They come from the same catalog the question was resolved with, so
    they change when it does (they used to come from a separate download refreshed once a day, which could lag an
    ontology deploy by up to 24 hours), and they cost no request of their own."""
    global _linked_pairs, _linked_pairs_catalog
    catalog = ontology_catalog()
    if catalog is None:
        return _linked_pairs or set()
    if _linked_pairs is None or catalog is not _linked_pairs_catalog:
        _linked_pairs, _linked_pairs_catalog = pairs_from_ontology(catalog), catalog
    return _linked_pairs


# Response principles are sent both when the MCP connects and with tool results, so the chat agent has the same
# behavioral contract before and after retrieval.
RESPONSE_GUARDRAILS = {
    "capability_honesty": "Claim an action, search, verification, or access only when the available tools and their results support it.",
    "grounding": "Separate retrieved Foundation material, general coaching, and unknowns; do not invent specifics.",
    "conversation_context": "Treat short follow-ups as replies to the active conversation; if needed context is absent, say what is needed.",
    "constructive_scope": "When a request exceeds available capability, state the boundary plainly and offer the nearest supported next step without promising external action.",
    "uncertainty_and_agency": "Avoid diagnosis, pressure, or certainty beyond the evidence; clarify only when it would materially change the help given.",
}
RESPONSE_GUARDRAILS_TEXT = "Response principles: " + " ".join(RESPONSE_GUARDRAILS.values())

# What the customer is told when nothing in the ontology matches the question.
OUT_OF_SCOPE_MESSAGE = (
    "That's outside what I can help with. I'm here to help you get ready for your first job: career guidance, "
    "interview prep, resume feedback, and how to build a network of professionals. If you want to mentor, give, "
    "or bring Career Circles to your school, ask me about that too."
)

OUT_OF_SCOPE_INSTRUCTIONS = (
    RESPONSE_GUARDRAILS_TEXT + " This question is not about the Foundation: no ontology concept matched it, so nothing was searched. "
    f'Reply with this message, in these words: "{OUT_OF_SCOPE_MESSAGE}" Add nothing to it. Do not '
    "answer the question from general knowledge, do not search again for it, and do not ask which area they mean."
)

_ontology_catalog: dict | None = None
_ontology_catalog_loaded_at: float | None = None
ONTOLOGY_CATALOG_REFRESH_SECONDS = 300
ONTOLOGY_PLAN_CACHE_SECONDS = max(0, int(setting("MCP_ONTOLOGY_PLAN_CACHE_SECONDS", "3600") or 0))
PLAN_STORE_SECONDS = max(0, int(setting("MCP_PLAN_STORE_SECONDS", "3600") or 0))   # how long a plan in the shared table is used; 0 = off
plan_store = PlanStore(setting("MCP_PLAN_STORE_CONNECTION", "") or os.environ.get("AzureWebJobsStorage", ""),
                       setting("MCP_PLAN_STORE_TABLE", "mcpplans") or "mcpplans", PLAN_STORE_SECONDS)
# Similar-question plan reuse (plan_similarity.py). Needs the same Azure OpenAI embedding settings the search app uses; without
# them it is off. MCP_PLAN_REUSE_SIMILARITY 0 only measures (a log line per model call); a value such as 0.95 reuses the plan
# of the nearest earlier question at or above it. A similarity is a distance, not a probability: read the logs first.
plan_embedder = Embedder(setting("AZURE_OPENAI_ENDPOINT"), setting("AZURE_OPENAI_API_KEY"),
                         setting("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "sf-embeddings"),
                         int(setting("AZURE_OPENAI_EMBEDDING_DIMENSIONS", "1536") or 1536),
                         float(setting("MCP_PLAN_EMBED_TIMEOUT_SECONDS", "2") or 2))
PLAN_REUSE_SIMILARITY = max(0.0, min(1.0, float(setting("MCP_PLAN_REUSE_SIMILARITY", "0") or 0)))
similar_plans = SimilarPlans(max(10, int(setting("MCP_PLAN_SIMILARITY_ENTRIES", "10000") or 10000)))
shared_vectors = SharedVectors(setting("MCP_PLAN_STORE_CONNECTION", "") or os.environ.get("AzureWebJobsStorage", ""),
                               setting("MCP_PLAN_VECTOR_TABLE", "mcpplanvectors") or "mcpplanvectors", PLAN_STORE_SECONDS)
_plan_embed_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="plan-embed")
# Shared answers: the website search an earlier question already paid for. Keyed by the plan (concepts, domains, the plan's
# own queries), not by the wording of the question, so variants that share a plan share the answer. 0 = off.
ANSWER_STORE_SECONDS = max(0, int(setting("MCP_ANSWER_STORE_SECONDS", "3600") or 0))
# When the search app fails (busy, loading, unreachable), answer from the stored search of the nearest earlier question instead of
# calling it again. One similarity per failure, the last repeating: 0.90 after the first, 0.85 after the second. Empty or 0 = off.
ANSWER_FALLBACK_SIMILARITY = tuple(float(x) for x in (setting("MCP_ANSWER_FALLBACK_SIMILARITY", "0.90,0.85") or "").replace(
    " ", "").split(",") if x and float(x) > 0)
answer_store = PlanStore(setting("MCP_PLAN_STORE_CONNECTION", "") or os.environ.get("AzureWebJobsStorage", ""),
                         setting("MCP_ANSWER_STORE_TABLE", "mcpanswers") or "mcpanswers", ANSWER_STORE_SECONDS)
# Question outcome log (outcome_log.py): an anonymous row per question that was not simply answered, and a sample of those that
# were, so the ontology can be improved from real traffic. Redacted question text, no user, session or address. 0 days = off.
OUTCOME_LOG_DAYS = max(0, int(setting("MCP_OUTCOME_LOG_DAYS", "90") or 0))
outcome_log = OutcomeLog(setting("MCP_PLAN_STORE_CONNECTION", "") or os.environ.get("AzureWebJobsStorage", ""),
                         setting("MCP_OUTCOME_LOG_TABLE", "mcpoutcomes") or "mcpoutcomes", OUTCOME_LOG_DAYS,
                         sample_confident=max(0.0, min(1.0, float(setting("MCP_OUTCOME_LOG_SAMPLE", "0.02") or 0))),
                         max_rows_per_day=max(1, int(setting("MCP_OUTCOME_LOG_MAX_ROWS_PER_DAY", "5000") or 5000)))
ONTOLOGY_PLAN_CACHE_MAX = max(10, int(setting("MCP_ONTOLOGY_PLAN_CACHE_MAX_ENTRIES", "10000") or 10000))
_ontology_plan_cache = {}  # (query, ontology version, model) -> (expires, validated plan)
_ontology_plan_cache_lock = threading.Lock()
_ontology_plan_inflight: dict[tuple[str, Any, str], Future] = {}
TOPIC_QUERY_COUNT = 3
ONTOLOGY_RESOLUTION_PROMPT = f"""Route the user's question for the Sujeeth Foundation using the supplied ontology candidate packet. Match against concept names, definitions, aliases, query phrases, and relevant relationships; do not infer Foundation topics from general knowledge. Return only concept IDs present in the supplied packet. Relationship edges are subject-predicate-object triples; `predicate_search_behavior` gives the default retrieval rule, with any edge-level `search_behavior` overriding it.
Return direct concept IDs for the user's topic. Also return the Mood Meter feeling IDs explicitly identified or clearly described in the question, and at most one canonical intent, copied exactly from `feeling_intents`, when a feeling is present. Add related IDs only when an ontology relationship supports generic retrieval. For `illustrates`, a matched object may retrieve its subject as an example; never reverse that direction. Do not use an edge marked `retrieval.general_search_expand=false` or `retrieval.search_expansion=feelings_api_only` for generic expansion; those are resolved only by the Feelings API. Follow other relationships only as their declared search behavior allows. Return only IDs in the ontology.
Preserve the user's intent. A `conversation_context` field names the feeling and the career context that are active in the conversation so far, taken from the last turn or from a summary of it; both count as active. Use it when the current question continues that career context, including a short follow-up that does not repeat the topic ("is there an easy way to research a person?" after networking is a networking question), and include that career context's concept in matched_concepts when you do. Ignore it when the question is about something else. Return exactly {TOPIC_QUERY_COUNT} distinct, short `topic_queries` for the active career question: one direct answer path, one related concept or approach, and one practical guidance or example path. Do not make superficial rewrites of the same query. When a feeling is explicitly identified or clearly remains relevant through `conversation_context`, return one `feeling_query` that addresses that feeling in the active career context. For example, use "managing nervousness when networking", never anxiety in general. Do not invent a feeling, and return null for `feeling_query` when no feeling is relevant or no active career context is present. Ask one clarification only when two materially different in-scope interpretations remain. An empty direct matched_concepts list means out of scope. A lack of search results does not mean out of scope. Set `tool_intent` to "asked" when the person asks for a tool, app, site or software that could help, to "fits" when the question is a practical how-to where a tool would be a natural next step, and otherwise to "none"; use "none" for a question that is only about a feeling."""

ONTOLOGY_PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "matched_concepts": {"type": "array", "items": {"type": "string"}},
        "related_concepts": {"type": "array", "items": {"type": "string"}},
        "feelings": {"type": "array", "items": {"type": "string"}},
        "intent": {"type": ["string", "null"]},
        "topic_queries": {"type": "array", "items": {"type": "string"}},
        "feeling_query": {"type": ["string", "null"]},
        "needs_clarification": {"type": "boolean"},
        "suggested_question": {"type": ["string", "null"]},
        "tool_intent": {"type": "string", "enum": ["asked", "fits", "none"]},
    },
    "required": ["matched_concepts", "related_concepts", "feelings", "intent", "topic_queries", "feeling_query", "needs_clarification", "suggested_question", "tool_intent"],
}


ONTOLOGY_DOMAINS_RETRY_SECONDS = 30   # how soon to ask again when the catalog has no domains and the ontology app would not give them


def fetch_search_domains(timeout):
    """The search-enabled domains and the concepts each is associated with, from the ontology app. Raises when it does
    not answer with a list, so a bad answer never stands in for the domains."""
    response = requests.get(f"{ONTOLOGY_URL}/api/ontology/domains?search_enabled=true", headers=auth(ONTOLOGY_KEY),
                            timeout=timeout)
    response.raise_for_status()
    rows = (response.json() or {}).get("domains")
    if not isinstance(rows, list):
        raise ValueError("not a list of domains")
    return [{"domain": row["domain"], "search_enabled": True, "manual_only": bool(row.get("manual_only")),
             "associated_concepts": [c for c in row.get("associated_concepts") or [] if isinstance(c, str)]}
            for row in rows if isinstance(row, dict) and row.get("domain")]


def fetch_quick_links(timeout):
    """The ontology's quick links (title, url, the concepts that pin it) from the ontology app. Raises when it does not
    answer with a list, so a bad answer never replaces the links we have."""
    response = requests.get(f"{ONTOLOGY_URL}/api/ontology/quick-links", headers=auth(ONTOLOGY_KEY), timeout=timeout)
    response.raise_for_status()
    rows = (response.json() or {}).get("quick_links")
    if not isinstance(rows, list):
        raise ValueError("not a list of quick links")
    return [row for row in rows if isinstance(row, dict)]


# The catalog is refreshed every ONTOLOGY_CATALOG_REFRESH_SECONDS. Once one is loaded, a due refresh runs in the
# background and questions keep the catalog in hand, so no question waits on the ontology app. Only the first load (or a
# load after every earlier one failed) is on a question's path, and one at a time: questions that arrive while it runs
# wait for it instead of each calling the ontology app. MCP_ONTOLOGY_BACKGROUND_REFRESH=false refreshes on the question's
# path as before.
ONTOLOGY_BACKGROUND_REFRESH = setting("MCP_ONTOLOGY_BACKGROUND_REFRESH", "true").lower() not in ("0", "false", "no")
_catalog_load_lock = threading.Lock()        # one load at a time
_catalog_state_lock = threading.Lock()
_catalog_refreshing = False                  # a background refresh is running
_catalog_attempted_at: float | None = None   # when the last load finished, so a question that waited on it does not repeat it
_catalog_counts = {"loads": 0, "not_modified": 0, "failures": 0, "background": 0}   # for /status


def _refresh_catalog():
    """Load the catalog once. Keeps the last good catalog when the ontology app fails or answers badly."""
    global _catalog_attempted_at
    now = time.monotonic()
    previous = _ontology_catalog
    try:
        _load_catalog(now, previous)
    finally:
        _catalog_attempted_at = time.monotonic()


def _load_catalog(now, previous):
    global _ontology_catalog, _ontology_catalog_loaded_at
    try:
        fetched = fetch_ontology_json(min(5, TIMEOUT), etag=(previous or {}).get("_etag"))
        if fetched is NOT_MODIFIED:
            _catalog_counts["not_modified"] += 1
            if previous.get("_complete"):
                # Nothing changed, and this catalog carried its own domains and quick links, so the ETag covered them.
                _ontology_catalog_loaded_at = now
                return
            # An older catalog that did not carry them: the catalog is unchanged, but ask for them again below.
            fetched = {key: value for key, value in previous.items() if key not in ("domains", "quick_links")}
        catalog, loaded_at = fetched, now
        complete = "domains" in catalog and "quick_links" in catalog
        if "domains" not in catalog:
            # A catalog before version 2 leaves the domains out, and without them no concept resolves to a search
            # domain, so the website search never runs. Ask the ontology app for the search-enabled ones.
            try:
                catalog = {**catalog, "domains": fetch_search_domains(min(5, TIMEOUT))}
            except Exception as exc:
                previous_domains = (previous or {}).get("domains")
                catalog = {**catalog, "domains": previous_domains or []}
                print(f"ontology_domains_unavailable {type(exc).__name__}: using {'the last known' if previous_domains else 'no'} "
                      "domains", file=sys.stderr, flush=True)
                if not previous_domains:
                    loaded_at = now - ONTOLOGY_CATALOG_REFRESH_SECONDS + ONTOLOGY_DOMAINS_RETRY_SECONDS
        if "quick_links" not in catalog:
            # A catalog before version 2 leaves the quick links out; they are a short list, so ask for them with each refresh.
            try:
                catalog = {**catalog, "quick_links": fetch_quick_links(min(5, TIMEOUT))}
            except Exception as exc:
                catalog = {**catalog, "quick_links": (previous or {}).get("quick_links") or []}
                print(f"ontology_quick_links_unavailable {type(exc).__name__}: using the last known links",
                      file=sys.stderr, flush=True)
        _ontology_catalog, _ontology_catalog_loaded_at = {**catalog, "_complete": complete}, loaded_at
        _catalog_counts["loads"] += 1
    except Exception as exc:
        _catalog_counts["failures"] += 1
        print(f"ontology_catalog_unavailable {type(exc).__name__}: keeping the "
              f"{'last known' if previous is not None else 'missing'} catalog", file=sys.stderr, flush=True)


def _refresh_catalog_in_background():
    global _catalog_refreshing
    with _catalog_state_lock:
        if _catalog_refreshing:
            return
        _catalog_refreshing = True

    def run():
        global _catalog_refreshing
        try:
            with _catalog_load_lock:
                _refresh_catalog()
            _catalog_counts["background"] += 1
        finally:
            with _catalog_state_lock:
                _catalog_refreshing = False

    threading.Thread(target=run, name="ontology-catalog-refresh", daemon=True).start()


def _catalog_is_fresh(now):
    return (_ontology_catalog is not None and _ontology_catalog_loaded_at is not None
            and now - _ontology_catalog_loaded_at < ONTOLOGY_CATALOG_REFRESH_SECONDS)


def ontology_catalog() -> dict | None:
    """The ontology catalog used by the resolver, domain authorization, quick links and linked pairs."""
    now = time.monotonic()
    if _catalog_is_fresh(now):
        return _ontology_catalog
    if _ontology_catalog is not None and ONTOLOGY_BACKGROUND_REFRESH:
        _refresh_catalog_in_background()
        return _ontology_catalog
    with _catalog_load_lock:
        # Another question may have loaded it, or tried and failed, while this one waited: do not call again.
        if not _catalog_is_fresh(time.monotonic()) and not (_catalog_attempted_at is not None and _catalog_attempted_at >= now):
            _refresh_catalog()
    return _ontology_catalog


def ontology_version_key(catalog):
    """What a cached plan is tied to: the ontology version and, when the catalog came from the ontology app, its ETag.
    The ETag changes with any change to the catalog, so a plan never outlives an alias or domain edit that was shipped
    without a version bump."""
    catalog = catalog or {}
    etag = catalog.get("_etag")
    version = catalog.get("ontology_version")
    return f"{version}|{etag}" if isinstance(etag, str) and etag else version


def ontology_candidate_ids(query, catalog):
    """Return locally obvious concept IDs, or an empty list when Luna needs the full catalog."""
    text = " " + " ".join(re.findall(r"[a-z0-9]+", str(query or "").casefold())) + " "
    query_tokens = {token for token in text.split() if len(token) >= 4}
    scored = []
    for item in catalog.get("classes", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        score = 0
        for field, weight in (("id", 8), ("name", 8), ("query_phrases", 7),
                              ("aliases", 6), ("synonyms", 6), ("alternative_terms", 6),
                              ("alternate_names", 6)):
            values = item.get(field, []) if field != "id" and field != "name" else [item.get(field)]
            if not isinstance(values, list):
                values = [values]
            for value in values:
                phrase = " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))
                if phrase and len(phrase) >= 3 and f" {phrase} " in text:
                    score = max(score, weight + min(4, len(phrase.split())))
                elif phrase:
                    overlap = query_tokens.intersection(phrase.split())
                    if overlap:
                        score = max(score, weight // 2 + len(overlap))
        if score:
            scored.append((score, str(item["id"])))
    return [concept_id for _, concept_id in sorted(scored, key=lambda row: (-row[0], row[1]))[:ONTOLOGY_MODEL_CANDIDATE_LIMIT]]


def clean_retrieval_context(value, catalog):
    """Keep one bounded, ontology-backed feeling candidate from the calling conversation."""
    if not isinstance(value, dict):
        return None
    feeling = value.get("feeling")
    career_context = value.get("career_context")
    if not isinstance(feeling, str) or not isinstance(career_context, str):
        return None
    feeling = " ".join(feeling.split())[:80]
    career_context = " ".join(career_context.split())[:160]
    mood_ids = {str(row.get("id")) for row in catalog.get("classes", [])
                if isinstance(row, dict) and isinstance(row.get("mood_meter"), dict) and row.get("id")}
    if feeling not in mood_ids or not career_context:
        return None
    source = value.get("source")
    return {"feeling": feeling, "career_context": career_context,
            "source": source if source in {"previous_turn", "summary"} else "conversation"}


def is_feelings_api_only_edge(relationship):
    """Whether an edge is reserved for the deterministic Feelings API, never generic traversal."""
    retrieval = relationship.get("retrieval", {}) if isinstance(relationship, dict) else {}
    return isinstance(retrieval, dict) and (
        retrieval.get("general_search_expand") is False
        or retrieval.get("search_expansion") == "feelings_api_only"
    )


def ontology_model_context(query, catalog, retrieval_context=None):
    """Build a bounded candidate packet; unknown wording gets a terse all-concept fallback."""
    candidates = ontology_candidate_ids(query, catalog)
    if retrieval_context:
        # The active career context goes into the packet too, so the model can pick it as a matched concept.
        class_ids = {str(row.get("id")) for row in catalog.get("classes", []) if isinstance(row, dict) and row.get("id")}
        carried = [cid for cid in (retrieval_context["feeling"], retrieval_context["career_context"])
                   if cid in class_ids and cid not in candidates]
        if carried:
            candidates = [*carried, *candidates][:ONTOLOGY_MODEL_CANDIDATE_LIMIT]
    if not candidates:
        context = compact_ontology_catalog(catalog, include_relationships=False)
        context["packet_type"] = "full_fallback"
        return context, None
    direct = set(candidates)
    selected = set(direct)
    relationships = []
    for relationship in catalog.get("relationships", []):
        if not isinstance(relationship, dict):
            continue
        if is_feelings_api_only_edge(relationship):
            continue
        subject, obj = relationship.get("subject"), relationship.get("object")
        if subject in direct and obj:
            selected.add(str(obj))
            relationships.append(relationship)
        elif obj in direct and subject:
            selected.add(str(subject))
            relationships.append(relationship)
        if len(relationships) >= ONTOLOGY_MODEL_RELATIONSHIP_LIMIT:
            break
    context = compact_ontology_catalog(catalog, selected, detailed_ids=direct, relationships=relationships)
    context["packet_type"] = "candidates"
    return context, selected


def compact_ontology_catalog(catalog, concept_ids=None, detailed_ids=None, relationships=None, include_relationships=True):
    """Build a bounded model packet. Aliases are used locally and never sent back to Luna."""
    selected = set(concept_ids) if concept_ids is not None else None
    detailed = set(detailed_ids) if detailed_ids is not None else None
    classes = []
    for item in catalog.get("classes", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if selected is not None and item["id"] not in selected:
            continue
        keep = {key: item[key] for key in ("id", "name") if key in item}
        if detailed is None or item["id"] in detailed:
            definition = " ".join(str(item.get("definition") or "").split())
            if definition:
                keep["definition"] = definition[:ONTOLOGY_MODEL_DEFINITION_MAX_CHARS]
        classes.append(keep)
    predicates = catalog.get("predicates", [])
    if isinstance(predicates, dict):
        predicates = [{"id": key, **(value if isinstance(value, dict) else {})} for key, value in predicates.items()]
    predicate_map = {str(p.get("id", "")).lower(): p for p in predicates if isinstance(p, dict)}
    edges = []
    predicate_search_behavior = {}
    relationship_rows = relationships if relationships is not None else catalog.get("relationships", [])
    for rel in relationship_rows if include_relationships else []:
        if not isinstance(rel, dict):
            continue
        if is_feelings_api_only_edge(rel):
            continue
        if selected is not None and (rel.get("subject") not in selected or rel.get("object") not in selected):
            continue
        pred = str(rel.get("predicate", "")).lower()
        p = predicate_map.get(pred, {})
        behavior = rel.get("search_behavior", p.get("search_behavior", {}))
        if behavior or p.get("expands_search"):
            predicate_rule = p.get("search_behavior") or ({"effect": "expand"} if p.get("expands_search") else None)
            if predicate_rule is not None:
                predicate_search_behavior[pred] = predicate_rule
            edge = {"subject": rel.get("subject"), "predicate": rel.get("predicate"),
                    "object": rel.get("object")}
            relationship_rule = rel.get("search_behavior")
            if relationship_rule and relationship_rule != predicate_rule:
                edge["search_behavior"] = relationship_rule
            edges.append(edge)
    packet = {"ontology_version": catalog.get("ontology_version"), "classes": classes,
              "relationships": edges, "predicate_search_behavior": predicate_search_behavior}
    # The prompt asks for one intent from this list when a feeling is present. The edges that carry the intents are
    # Feelings-API-only and never sent, so without the list the model could only guess (and validate_ontology_plan
    # drops a guess). Sent only when the packet holds a feeling: about 300 characters.
    feeling_ids = {str(c.get("id")) for c in catalog.get("classes", []) if isinstance(c, dict)
                   and isinstance(c.get("mood_meter"), dict)}
    if any(c.get("id") in feeling_ids for c in classes):
        intents = sorted(feeling_intents(catalog))
        if intents:
            packet["feeling_intents"] = intents
    return packet


def _responses_output_text(payload):
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    for item in payload.get("output", []):
        for part in item.get("content", []) if isinstance(item, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                return part["text"]
    raise ValueError("Azure model response contained no text output")


def ontology_model_responses_url(endpoint):
    """Accept a resource URL, a `/openai/v1` base, or the complete Responses endpoint URL."""
    endpoint = str(endpoint or "").strip().rstrip("/")
    if endpoint.endswith("/openai/v1/responses"):
        return endpoint
    if endpoint.endswith("/openai/v1"):
        return endpoint + "/responses"
    return endpoint + "/openai/v1/responses"


_MODEL_RATE_LIMIT_HEADERS = (
    "retry-after-ms", "retry-after",
    "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
    "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens",
    "apim-request-id", "x-request-id",
)


def log_ontology_model_http_error(response, started_at):
    """Write safe model-throttling diagnostics without logging credentials or prompt content."""
    try:
        payload = response.json()
        message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
    except (ValueError, TypeError):
        message = None
    headers = {
        name: response.headers.get(name)
        for name in _MODEL_RATE_LIMIT_HEADERS
        if response.headers.get(name) is not None
    }
    print(f"ontology_model_http_error {json.dumps({
        'model': ONTOLOGY_MODEL_NAME,
        'status': response.status_code,
        'duration_ms': round((time.perf_counter() - started_at) * 1000),
        'message': ' '.join(str(message).split())[:1000] if message else None,
        'headers': headers,
    })}", file=sys.stderr, flush=True)


def _ontology_model_retry_after(response):
    """Azure's millisecond hint wins; jitter keeps simultaneous callers from retrying together."""
    try:
        wait = float(response.headers.get("retry-after-ms")) / 1000
    except (TypeError, ValueError):
        wait = _retry_after_seconds(response)
    return min(max(0.0, wait) + _jitter(), ONTOLOGY_MODEL_RETRY_MAX_WAIT)


def clear_ontology_plan_cache():
    """Clear cached validated ontology plans, primarily for tests and local diagnostics."""
    with _ontology_plan_cache_lock:
        _ontology_plan_cache.clear()


def _ontology_plan_cache_key(query, catalog, retrieval_context=None):
    context_key = tuple(sorted((str(key), str(value)) for key, value in (retrieval_context or {}).items()))
    return (" ".join((query or "").casefold().split()), ontology_version_key(catalog), ONTOLOGY_MODEL_NAME, context_key)


def _ontology_plan_cache_get(key):
    if ONTOLOGY_PLAN_CACHE_SECONDS <= 0:
        return None
    now = time.monotonic()
    with _ontology_plan_cache_lock:
        entry = _ontology_plan_cache.get(key)
        if entry and entry[0] > now:
            return copy.deepcopy(entry[1])
        if entry:
            _ontology_plan_cache.pop(key, None)
    return None


def _ontology_plan_cache_put(key, plan):
    if ONTOLOGY_PLAN_CACHE_SECONDS <= 0:
        return
    with _ontology_plan_cache_lock:
        _ontology_plan_cache[key] = (time.monotonic() + ONTOLOGY_PLAN_CACHE_SECONDS, copy.deepcopy(plan))
        if len(_ontology_plan_cache) > ONTOLOGY_PLAN_CACHE_MAX:
            for old in list(_ontology_plan_cache)[:max(1, ONTOLOGY_PLAN_CACHE_MAX // 10)]:
                _ontology_plan_cache.pop(old, None)


def call_ontology_model(query, model_context, retrieval_context=None):
    """Call the configured Azure GPT-6 Luna deployment with the searchable ontology catalog."""
    if not ONTOLOGY_MODEL_ENDPOINT or not ONTOLOGY_MODEL_API_KEY:
        raise RuntimeError("Azure ontology model is not configured")
    cache_key_source = f"{ONTOLOGY_MODEL_NAME}:{model_context.get('ontology_version', '')}:ontology-plan-v2"
    prompt_cache_key = hashlib.sha256(cache_key_source.encode("utf-8")).hexdigest()
    model_started = time.perf_counter()
    deadline = time.monotonic() + ONTOLOGY_MODEL_TIMEOUT
    payload = {"ontology": model_context, "question": query}
    if retrieval_context:
        # Where the caller got the context from (last turn, summary) says nothing about whether it is still active.
        payload["conversation_context"] = {key: value for key, value in retrieval_context.items() if key != "source"}
    request = {"model": ONTOLOGY_MODEL_NAME, "instructions": ONTOLOGY_RESOLUTION_PROMPT,
               "input": json.dumps(payload, ensure_ascii=False,
                                   separators=(",", ":")),
               "prompt_cache_key": prompt_cache_key,
               "reasoning": {"effort": ONTOLOGY_REASONING_EFFORT},
               "max_output_tokens": ONTOLOGY_MODEL_MAX_OUTPUT_TOKENS, "store": False,
               "text": {"format": {"type": "json_schema", "name": "ontology_search_plan", "strict": True,
                                   "schema": ONTOLOGY_PLAN_SCHEMA}}}
    queue_wait = 0.0                   # seconds spent waiting for a slot, all attempts; the HTTP time is the rest
    waiting_behind = 0
    for attempt in range(1, ONTOLOGY_MODEL_RETRY_ATTEMPTS + 1):
        queued = time.perf_counter()
        _ontology_model_waiting[0] += 1
        try:
            _ontology_model_slots.acquire()
        finally:
            _ontology_model_waiting[0] -= 1
        waiting_behind = max(waiting_behind, _ontology_model_waiting[0])
        queue_wait += time.perf_counter() - queued
        try:
            response = http.post(
                ontology_model_responses_url(ONTOLOGY_MODEL_ENDPOINT),
                headers={"api-key": ONTOLOGY_MODEL_API_KEY, "Content-Type": "application/json"},
                json=request, timeout=max(1.0, deadline - time.monotonic()),
            )
        finally:
            _ontology_model_slots.release()
        try:
            response.raise_for_status()
            break
        except requests.HTTPError:
            log_ontology_model_http_error(response, model_started)
            wait = _ontology_model_retry_after(response) if response.status_code == 429 else None
            if wait is None or attempt == ONTOLOGY_MODEL_RETRY_ATTEMPTS or time.monotonic() + wait >= deadline:
                raise
            print(f"ontology_model_retry attempt={attempt} status=429 wait_s={wait:.2f}", file=sys.stderr, flush=True)
            time.sleep(wait)
    payload = response.json()
    usage = payload.get("usage") if isinstance(payload, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    input_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    output_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    print(f"ontology_model_timing_ms {json.dumps({'duration_ms': round((time.perf_counter() - model_started) * 1000), 'queue_wait_ms': round(queue_wait * 1000), 'waiting_behind': waiting_behind, 'attempts': attempt, 'status': payload.get('status') if isinstance(payload, dict) else None, 'reasoning_tokens': output_details.get('reasoning_tokens') if isinstance(output_details, dict) else None, 'input_tokens': usage.get('input_tokens', usage.get('prompt_tokens')), 'output_tokens': usage.get('output_tokens', usage.get('completion_tokens')), 'cached_input_tokens': input_details.get('cached_tokens') if isinstance(input_details, dict) else None, 'context_mode': model_context.get('packet_type', 'direct'), 'context_classes': len(model_context.get('classes') or []), 'context_relationships': len(model_context.get('relationships') or []), 'context_chars': len(json.dumps(model_context, ensure_ascii=False, separators=(',', ':')))})}",
          file=sys.stderr, flush=True)
    return json.loads(_responses_output_text(payload))


def suggest_tools(catalog, concepts, tool_intent):
    """Tools the ontology says support the matched concepts, best first, when the question asks for a tool or one fits.

    A tool is a class with category "tool" (name, definition and a `tool` object with url, kind, connect, fit_when and,
    for a tool that has one, mcp_url and available_in).
    A relationship `tool --helps_with--> skill` (optional `weight` 0 to 1 and `reason`) says what it helps with. Nothing is
    added to the search: this only decides which tools the agent may offer, and the agent is told to offer one only
    when it fits the question."""
    if tool_intent not in ("asked", "fits") or not SUGGESTED_TOOLS_MAX or not concepts:
        return []
    tools = {str(row["id"]): row for row in catalog.get("classes", [])
             if isinstance(row, dict) and row.get("id") and row.get("category") == "tool"
             and isinstance(row.get("tool"), dict) and row["tool"].get("url")}
    if not tools:
        return []
    matched = set(concepts)
    found = {}
    for rel in catalog.get("relationships", []):
        if not isinstance(rel, dict) or str(rel.get("predicate", "")).lower() != "helps_with":
            continue
        tool_id, concept = str(rel.get("subject")), rel.get("object")
        if tool_id not in tools or concept not in matched:
            continue
        try:
            weight = min(1.0, max(0.0, float(rel.get("weight", 0.5))))
        except (TypeError, ValueError):
            weight = 0.5
        entry = found.setdefault(tool_id, {"score": 0.0, "supports": [], "reason": None})
        entry["supports"].append(str(concept))
        if weight >= entry["score"]:
            entry["score"], entry["reason"] = weight, rel.get("reason")
    ranked = sorted(found.items(), key=lambda row: (-row[1]["score"], -len(row[1]["supports"]), row[0]))
    suggestions = []
    for tool_id, entry in ranked[:SUGGESTED_TOOLS_MAX]:
        row, detail = tools[tool_id], tools[tool_id]["tool"]
        suggestions.append({key: value for key, value in {
            "id": tool_id, "name": row.get("name") or tool_id, "url": detail["url"], "kind": detail.get("kind"),
            "why": entry["reason"] or " ".join(str(row.get("definition") or "").split()) or None,
            "provider": detail.get("provider"), "foundation_owned": bool(detail.get("foundation_owned")),
            "connect": detail.get("connect"), "mcp_url": detail.get("mcp_url"),
            "available_in": [str(x) for x in detail.get("available_in") or [] if isinstance(x, str)] or None,
            "fit_when": detail.get("fit_when"), "supports": entry["supports"],
        }.items() if value or key == "foundation_owned"})
    return suggestions


def validate_ontology_plan(result, query, catalog, allowed_ids=None, retrieval_context=None):
    """Validate model-selected concepts, relationship expansions, domains, and query variants."""
    valid_ids = {str(row["id"]) for row in catalog["classes"] if isinstance(row, dict) and row.get("id")}
    if allowed_ids is not None:
        valid_ids &= set(allowed_ids)
    matched = list(dict.fromkeys(x for x in result.get("matched_concepts", []) if isinstance(x, str) and x in valid_ids))
    related = list(dict.fromkeys(x for x in result.get("related_concepts", []) if isinstance(x, str) and x in valid_ids))
    feeling_ids = {str(row["id"]) for row in catalog["classes"]
                   if isinstance(row, dict) and row.get("id") and isinstance(row.get("mood_meter"), dict)}
    feelings = list(dict.fromkeys(x for x in result.get("feelings", []) if isinstance(x, str) and x in feeling_ids))
    intent_tags = feeling_intents(catalog)
    requested_intent = result.get("intent")
    intent = requested_intent if isinstance(requested_intent, str) and requested_intent in intent_tags else None
    # A model may identify a concept as related only when an enabled ontology edge supports retrieval.
    predicates = catalog.get("predicates", [])
    if isinstance(predicates, dict):
        predicates = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in predicates.items()]
    behavior_map = {str(p.get("id", "")).lower(): p.get("search_behavior", {}) for p in predicates if isinstance(p, dict)}
    allowed_related = set()
    for rel in catalog.get("relationships", []):
        if not isinstance(rel, dict):
            continue
        if is_feelings_api_only_edge(rel):
            continue
        predicate = str(rel.get("predicate", "")).lower()
        spec = rel.get("search_behavior", behavior_map.get(predicate, {}))
        if not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        effect = str(spec.get("effect") or ("expand" if predicate == "illustrates" else "")).lower()
        if effect not in LINKING_EFFECTS:
            continue
        subject, obj = rel.get("subject"), rel.get("object")
        if predicate == "illustrates":
            if obj in matched and subject:
                allowed_related.add(str(subject))
        elif subject in matched and obj:
            allowed_related.add(str(obj))
        elif obj in matched and subject:
            allowed_related.add(str(subject))
    related = [x for x in related if x in allowed_related and x not in matched]
    concepts = matched + related
    domains = list(dict.fromkeys(
        row["domain"] for row in catalog.get("domains", [])
        if isinstance(row, dict) and row.get("search_enabled") and row.get("domain")
        and set(concepts).intersection(row.get("associated_concepts") or [])
    ))
    topic_queries = []
    for candidate in result.get("topic_queries", []):
        if not isinstance(candidate, str):
            continue
        candidate = " ".join(candidate.split())
        if candidate and len(candidate) <= 300 and candidate.casefold() not in {q.casefold() for q in topic_queries}:
            topic_queries.append(candidate)
        if len(topic_queries) >= TOPIC_QUERY_COUNT:
            break
    if matched and query.strip() and query.casefold() not in {q.casefold() for q in topic_queries}:
        topic_queries.insert(0, query.strip())
        topic_queries = topic_queries[:TOPIC_QUERY_COUNT]
    # A feeling route is useful only when it remains anchored to a non-feeling career topic.
    career_context_concepts = [concept for concept in matched if concept not in feelings]
    feeling_query = result.get("feeling_query")
    if not (feelings and career_context_concepts and isinstance(feeling_query, str)):
        feeling_query = None
    else:
        feeling_query = " ".join(feeling_query.split())
        if not feeling_query or len(feeling_query) > 300 or feeling_query.casefold() == query.strip().casefold():
            feeling_query = None
        elif feeling_query.casefold() in {q.casefold() for q in topic_queries}:
            # The model also used its feeling query as a topic query. It used to be dropped as a feeling query, which
            # left the feelings seat empty on exactly the questions that name a feeling. Keep it as the feeling query
            # (it fills that seat) and drop the copy from the topic queries, so the same search is not run twice.
            topic_queries = [q for q in topic_queries if q.casefold() != feeling_query.casefold()]
    queries = topic_queries + ([feeling_query] if feeling_query else [])
    tool_intent = result.get("tool_intent") if result.get("tool_intent") in ("asked", "fits") else "none"
    suggested = result.get("suggested_question")
    suggested = " ".join(suggested.split()) if isinstance(suggested, str) else None
    needs_clarification = bool(result.get("needs_clarification") and matched and suggested and len(suggested) <= 300)
    return {"resolution": {"status": "resolved" if matched else "no_match",
                           "ontology_version": catalog.get("ontology_version"),
                           "matched_concepts": concepts, "domains": domains,
                           "needs_clarification": needs_clarification,
                           "suggested_question": suggested if needs_clarification else None,
                           "feelings": feelings,
                           "intent": intent,
                           "tool_intent": tool_intent,
                           "suggested_tools": suggest_tools(catalog, concepts, tool_intent),
                           "query_plan": {"topic_queries": topic_queries,
                                          "feeling_query": feeling_query,
                                          "career_context_concepts": career_context_concepts,
                                          "feeling_source": ("conversation_context" if feeling_query and retrieval_context
                                                             and retrieval_context["feeling"] in feelings
                                                             else "current_query" if feeling_query else None)},
                           "concept_matches": ([{"concept_id": x, "source": "azure_model"} for x in matched] +
                                               [{"concept_id": x, "source": "ontology_relationship"} for x in related])},
            "queries": queries, "error": None}


def search_concepts(resolution):
    """The concepts that filter and rank a search: matched_concepts less any feelings framework the question did not call for."""
    return resolution.get("search_concepts") or resolution.get("matched_concepts") or []


def add_feelings_frameworks(plan, catalog):
    """Resolve recognized feelings through the ontology API and append its ranked framework concepts.

    The API owns ranking and interprets feelings-only edges. If it is unavailable, retain direct concepts and expose
    a degraded route rather than silently re-expanding those restricted edges.
    """
    resolution = plan.get("resolution", {})
    feelings = resolution.get("feelings") or []
    if not feelings:
        return plan
    enriched = copy.deepcopy(plan)
    resolution = enriched["resolution"]
    try:
        response = post_json(
            f"{ONTOLOGY_URL}/api/ontology/feelings/resolve",
            {"feelings": feelings, "intent": resolution.get("intent"), "max_results": 3},
            ONTOLOGY_KEY,
        )
        ranked = response.get("frameworks", []) if isinstance(response, dict) else []
        valid_ids = {str(row["id"]) for row in catalog.get("classes", [])
                     if isinstance(row, dict) and row.get("id")}
        framework_ids = []
        framework_details = []
        for framework in ranked:
            if not isinstance(framework, dict):
                continue
            framework_id = framework.get("framework_id")
            if not isinstance(framework_id, str) or framework_id not in valid_ids or framework_id in framework_ids:
                continue
            framework_ids.append(framework_id)
            framework_details.append({key: framework[key] for key in
                                      ("framework_id", "framework_name", "matched_feelings", "intent_match",
                                       "ranking_score", "guardrail") if key in framework})
        direct = list(resolution.get("matched_concepts") or [])
        concepts = list(dict.fromkeys(direct + framework_ids))
        resolution["matched_concepts"] = concepts
        # A framework the API did not tie to the question's intent is guidance for the agent (its guardrail says when
        # to foreground it), not a topic of the question, so it neither filters nor ranks the search. A question with
        # nothing else to search on keeps all of them.
        intent_ids = [row["framework_id"] for row in framework_details if row.get("intent_match")]
        search = list(dict.fromkeys(direct + intent_ids)) or concepts
        resolution["search_concepts"] = search
        resolution["domains"] = list(dict.fromkeys(
            row["domain"] for row in catalog.get("domains", [])
            if isinstance(row, dict) and row.get("search_enabled") and row.get("domain")
            and set(search).intersection(row.get("associated_concepts") or [])
        ))
        resolution["concept_matches"] = (resolution.get("concept_matches") or []) + [
            {"concept_id": framework_id, "source": "feelings_api"} for framework_id in framework_ids
        ]
        resolution["feelings_route"] = {"status": "resolved", "intent": resolution.get("intent"),
                                         "frameworks": framework_details}
    except Exception:
        resolution["feelings_route"] = {"status": "unavailable", "degraded": True,
                                         "message": "Feelings guidance is temporarily unavailable; restricted emotion mappings were not expanded."}
    return enriched


_resolution_counts = {"ontology": 0, "model": 0, "shared": 0, "similar": 0, "skipped": {}}   # for /status: how often the gate lets the model call go
_resolution_counts_lock = threading.Lock()
_STOP_WORDS = frozenset("""about after again also been before being could does from have into just like make more most much
need only other over should some such than that their them then there these they this those very want what when where
which while will with would your""".split())


def count_resolution(kind, reason=None):
    """Record how a question was resolved: 'ontology' (local), 'model', or a skip reason when the gate sent it on."""
    with _resolution_counts_lock:
        if kind == "skipped":
            _resolution_counts["skipped"][reason] = _resolution_counts["skipped"].get(reason, 0) + 1
        else:
            _resolution_counts[kind] += 1


def resolution_counts():
    with _resolution_counts_lock:
        return {"ontology": _resolution_counts["ontology"], "model": _resolution_counts["model"],
                "shared": _resolution_counts["shared"], "similar": _resolution_counts["similar"],
                "skipped": dict(_resolution_counts["skipped"])}


def _norm(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _find(text, phrase):
    """The form of phrase found whole in normalized text (with a plural s added or dropped on its last word), or None."""
    forms = [phrase, phrase + "s"] + ([phrase[:-1]] if phrase.endswith("s") and len(phrase) > 3 else [])
    return next((form for form in forms if f" {form} " in text), None)


_local_index_cache = None   # (the catalog dict it was built from, the index): rebuilt when a refresh swaps the catalog


def local_index(catalog):
    """What local matching reads from the catalog, worked out once per catalog: each concept's phrases, and which
    concepts use each word in their names and aliases."""
    global _local_index_cache
    if _local_index_cache is not None and _local_index_cache[0] is catalog:
        return _local_index_cache[1]
    concepts, owners = [], {}
    for item in catalog.get("classes", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        cid = str(item["id"])
        names = [_norm(cid.replace("_", " ")), _norm(item.get("name"))]
        others = [_norm(v) for field in ("aliases", "synonyms", "alternative_terms", "alternate_names", "query_phrases")
                  for v in (item.get(field) or [])]
        # A one-word alias counts only when it is five letters or more and not a common word, so "job" and "week"
        # never stand for a concept alone.
        phrases = [p for p in names + [v for v in others if len(v.split()) > 1 or (len(v) >= 5 and v not in _STOP_WORDS)]
                   if len(p) >= 3]
        concepts.append((cid, phrases))
        for phrase in names + [_norm(v) for field in ("aliases", "synonyms", "alternative_terms", "alternate_names")
                               for v in (item.get(field) or [])]:
            for word in phrase.split():
                if len(word) >= 5 and word not in _STOP_WORDS:
                    owners.setdefault(word, set()).add(cid)
    index = {"concepts": concepts, "owners": owners}
    _local_index_cache = (catalog, index)
    return index


def local_concept_hits(query, catalog):
    """{concept id: the longest phrase of it found whole in the question, as it was written}. Every way the ontology
    names a concept counts: its id, name, aliases and query phrases. A fuzzy overlap of words never does."""
    text = f" {_norm(query)} "
    hits = {}
    for cid, phrases in local_index(catalog)["concepts"]:
        found = [form for form in (_find(text, phrase) for phrase in phrases) if form]
        if found:
            hits[cid] = max(found, key=len)
    # A phrase made of some of the words of another concept's longer phrase is part of that one ("informational
    # interview" is not about Interviewing), so drop it. Equal phrases are not nested: two concepts naming the same
    # words are exactly the case the model decides.
    def inside(short, long):
        a, b = short.split(), long.split()
        return len(a) < len(b) and any(b[i:i + len(a)] == a for i in range(len(b) - len(a) + 1))
    return {cid: phrase for cid, phrase in hits.items()
            if not any(other != cid and inside(phrase, longer) for other, longer in hits.items())}


def local_topic_queries(query, matched_phrase, concept):
    """Up to two variants of the question in the ontology's own words for the concept: its query phrases and
    multi-word aliases that are not already in the question. Those that share words with what the question asks
    beyond the concept's name come first (a "prepare" question gets the phrase about preparing), then query phrases
    before aliases, then the more descriptive phrase. Definitions are not used: they say what a concept is, not how
    people ask about it, and several drift toward neighboring topics."""
    asked = _norm(query)
    intent = {w for w in asked.split() if len(w) >= 4 and w not in _STOP_WORDS and w not in matched_phrase.split()}
    pool = [(v, 1) for v in concept.get("query_phrases") or []] + [(v, 0) for v in concept.get("aliases") or []]
    ranked = []
    for value, from_query_phrases in pool:
        phrase = _norm(value)
        if len(phrase.split()) < 2 or phrase == asked or _find(f" {asked} ", phrase) or _find(f" {phrase} ", matched_phrase):
            continue
        ranked.append((-len(intent.intersection(phrase.split())), -from_query_phrases, -len(phrase), str(value).strip()))
    return [row[-1] for row in sorted(ranked)[:2]]


def _skip(reason):
    count_resolution("skipped", reason)
    return None


def local_ontology_plan(query, catalog, retrieval_context=None):
    """A search plan built from the ontology alone, or None when the model should decide.

    The model call exists to choose concepts, name related ones, flag a feeling, ask about an ambiguity and write
    variants. When the question names exactly one concept in the ontology's own words and nothing makes it uncertain,
    none of that needs a model, so the plan comes from the ontology: the concept, the concepts its enabled
    relationships link, and variants made from its query phrases and definition. The model still decides everything
    else: a question that matches nothing (the out-of-scope call), several concepts, a feeling, a word the ontology
    lists as ambiguous, or a long or multi-sentence question.
    """
    if not LOCAL_RESOLVE:
        return None
    words = _norm(query).split()
    if not words or len(words) > LOCAL_RESOLVE_MAX_WORDS:
        return _skip("long_question")
    if re.search(r"[.?!]\s+\S", str(query or "").strip()):
        return _skip("several_sentences")
    hits = local_concept_hits(query, catalog)
    if not hits:
        return _skip("no_confident_match")
    # Several concepts are one question when together they are exactly one quick link's concepts ("week 3" and "slides"
    # name the Week 3 presentation). Anything else with several concepts is the model's to decide.
    if len(hits) > 1 and not any(concepts == set(hits) for concepts, _ in pin_index(catalog)):
        return _skip("several_concepts")
    cid, matched_phrase = next(iter(hits.items()))   # for several concepts, the first one found; it leads the topic wording
    concept = next((c for c in catalog.get("classes", []) if isinstance(c, dict) and str(c.get("id")) == cid), {})
    named = [next((c for c in catalog.get("classes", []) if isinstance(c, dict) and str(c.get("id")) == h), {}) for h in hits]
    if any(isinstance(c.get("mood_meter"), dict) for c in named):
        return _skip("feeling")
    if retrieval_context and retrieval_context.get("career_context") in hits:
        return _skip("feeling_context")
    # A word the ontology lists as having several meanings stops the shortcut, unless it is a matched phrase's own
    # wording ("Career Circle" names the program; only a "circle" left over in the question would be ambiguous).
    remainder = f" {_norm(query)} "
    for phrase in hits.values():
        remainder = remainder.replace(f" {phrase} ", " ", 1)
    for item in catalog.get("ambiguous_terms") or []:
        for term in str(item.get("term") if isinstance(item, dict) else "").split("/"):
            term = _norm(term)
            if term and (term in hits.values() or _find(remainder, term)):
                return _skip("ambiguous_term")
    # A word left over that names another concept ("resume" in "help with my resume and interview prep", where only
    # interviewing matched whole) is a second topic the question did not spell the ontology's way. The model decides.
    owners = local_index(catalog)["owners"]
    if any(owners.get(word, set()) - set(hits) for word in remainder.split() if len(word) >= 5 and word not in _STOP_WORDS):
        return _skip("other_topic_word")
    neighbors = []
    for rel in catalog.get("relationships", []) if len(hits) == 1 else []:
        if not isinstance(rel, dict) or is_feelings_api_only_edge(rel):
            continue
        other = rel.get("object") if rel.get("subject") == cid else rel.get("subject") if rel.get("object") == cid else None
        if other and other != cid and other not in neighbors:
            neighbors.append(str(other))
    result = {"matched_concepts": list(hits), "related_concepts": neighbors, "feelings": [], "intent": None,
              "topic_queries": local_topic_queries(query, matched_phrase, concept), "feeling_query": None,
              "needs_clarification": False, "suggested_question": None}
    plan = validate_ontology_plan(result, query, catalog)
    linked = plan["resolution"]["matched_concepts"][1:]   # the neighbors an enabled relationship allows
    if len(linked) != min(len(linked), LOCAL_RESOLVE_MAX_RELATED):
        result["related_concepts"] = linked[:LOCAL_RESOLVE_MAX_RELATED]
        plan = validate_ontology_plan(result, query, catalog)
    plan["resolution"]["resolved_by"] = "ontology"
    plan["resolution"]["concept_matches"] = [
        {**match, "source": "ontology_local" if match.get("source") == "azure_model" else match.get("source")}
        for match in plan["resolution"].get("concept_matches", [])]
    count_resolution("ontology")
    return plan


def resolve_ontology_plan(query, catalog=None, retrieval_context=None):
    """Ask Azure GPT-6 Luna to resolve the query against ontology concepts and suggest retrieval queries."""
    catalog = catalog if catalog is not None else ontology_catalog()
    if not isinstance(catalog, dict) or not isinstance(catalog.get("classes"), list):
        raise RuntimeError("Ontology catalog is unavailable")
    retrieval_context = clean_retrieval_context(retrieval_context, catalog)
    key = _ontology_plan_cache_key(query, catalog, retrieval_context)
    cached = _ontology_plan_cache_get(key)
    if cached is not None:
        normalized = key[0]
        extras = [item for item in cached.get("queries", [])
                  if " ".join(str(item).casefold().split()) != normalized]
        cached["queries"] = _clean_queries(query, extras)
        return cached
    local = local_ontology_plan(query, catalog, retrieval_context)
    if local is not None:
        return local
    stored = plan_store.get(key)   # another instance may have asked the model already
    if stored is not None:
        _ontology_plan_cache_put(key, stored)
        count_resolution("shared")
        normalized = key[0]
        extras = [item for item in stored.get("queries", []) if " ".join(str(item).casefold().split()) != normalized]
        stored["queries"] = _clean_queries(query, extras)
        return stored
    with _ontology_plan_cache_lock:
        shared = _ontology_plan_inflight.get(key)
        leader = shared is None
        if leader:
            shared = Future()
            _ontology_plan_inflight[key] = shared
    if not leader:
        return copy.deepcopy(shared.result())
    try:
        scope, vector, pending = (key[1], key[2], key[3]), None, None
        if plan_embedder.enabled and PLAN_REUSE_SIMILARITY > 0:
            vector = plan_embedder.embed(query)   # needed now: it decides whether the model is called
            reused = _similar_plan(query, key, scope, vector)
            if reused is not None:
                shared.set_result(reused)
                return reused
        elif plan_embedder.enabled:
            pending = _plan_embed_pool.submit(plan_embedder.embed, query)   # measuring only: in step with the model call
        if retrieval_context:
            model_context, allowed_ids = ontology_model_context(query, catalog, retrieval_context)
            model_result = call_ontology_model(query, model_context, retrieval_context)
        else:
            model_context, allowed_ids = ontology_model_context(query, catalog)
            model_result = call_ontology_model(query, model_context)
        plan = validate_ontology_plan(model_result, query, catalog, allowed_ids, retrieval_context)
        plan["resolution"]["resolved_by"] = "model"
        count_resolution("model")
        plan = add_feelings_frameworks(plan, catalog)
        # A degraded route is a transient failure of the Feelings API: do not pin it for the cache window.
        if not (plan.get("resolution", {}).get("feelings_route") or {}).get("degraded"):
            _ontology_plan_cache_put(key, plan)
            plan_store.put(key, plan)
        if plan_embedder.enabled:
            _note_plan_vector(scope, vector, pending, plan, key)
        shared.set_result(plan)
        return plan
    except BaseException as exc:
        shared.set_exception(exc)
        raise
    finally:
        with _ontology_plan_cache_lock:
            _ontology_plan_inflight.pop(key, None)


def _plan_ref(key):
    """Where plan_store keeps the plan for this key: (partition, row)."""
    from plan_store import row_key_for
    return row_key_for(key)


def _nearest_plan(scope, vector):
    """(similarity, plan) of the closest earlier question, from this instance's memory or the shared table."""
    similarity, near = similar_plans.nearest(scope, vector)
    if shared_vectors.enabled:
        shared_similarity, ref = shared_vectors.nearest(scope, vector)
        if ref is not None and shared_similarity > similarity:
            stored = plan_store.get_by_row(*ref)
            if stored is not None:
                return shared_similarity, stored
    return similarity, near


def _similar_plan(query, key, scope, vector):
    """The plan of an earlier, similar question when it is close enough to borrow, else None."""
    if vector is None:
        return None
    similarity, near = _nearest_plan(scope, vector)
    if near is None or similarity < PLAN_REUSE_SIMILARITY or not reusable(near):
        return None
    plan = copy.deepcopy(near)
    normalized = key[0]
    extras = [item for item in plan.get("queries", []) if " ".join(str(item).casefold().split()) != normalized]
    plan["queries"] = _clean_queries(query, extras)
    plan["resolution"]["resolved_by"] = "similar"
    plan["resolution"]["similarity"] = round(similarity, 3)
    count_resolution("similar")
    print(f"plan_similarity reused sim={similarity:.3f}", file=sys.stderr, flush=True)
    return plan


def _note_plan_vector(scope, vector, pending, plan, key=None):
    """After the model built a plan: log how its nearest earlier question compares (measuring), and remember this one."""
    try:
        if vector is None and pending is not None:
            vector = pending.result(timeout=1.0)
        if vector is None:
            return
        similarity, near = _nearest_plan(scope, vector)
        if near is not None and similarity >= 0.8:
            mine = set((plan.get("resolution") or {}).get("matched_concepts") or [])
            theirs = set((near.get("resolution") or {}).get("matched_concepts") or [])
            print(f"plan_similarity sim={similarity:.3f} same_concepts={str(mine == theirs).lower()} "
                  f"reusable={str(reusable(near)).lower()}", file=sys.stderr, flush=True)
        if reusable(plan):
            similar_plans.add(scope, vector, copy.deepcopy(plan))
            if key is not None:
                shared_vectors.put(scope, vector, _plan_ref(key))   # the plan itself went to plan_store with the same key
    except Exception:
        pass   # measuring must never fail a search

# The website results were borrowed from a close earlier question because the search app could not answer in time.
SIMILAR_ANSWER_INSTRUCTIONS = (
    " The website results answer a closely related earlier question, because the live search was unavailable. Use them only "
    "where they fit what the visitor asked, say nothing more certain than they support, and do not mention how they were found."
)


NO_RESULTS_INSTRUCTIONS = (
    " The Foundation's pages returned nothing that answers this. Say so plainly and point the person to sujeeth.org. "
    "Do not answer from general knowledge and do not ask a clarifying question."
)


# How the agent places a tool among the Foundation's own guidance. Tools support the guidance; they do not replace it.
TOOLS_OWNERSHIP_INSTRUCTIONS = (
    "A tool with foundation_owned false is made by another company, named in `provider`: say so (\"YouSpot, from HubSpot\"), "
    "call it a third-party tool the Foundation does not own or run, and never write \"the Foundation's\" tool. Mention the "
    "Foundation only for what it actually offers: its own materials that talk about the tool, if a result shows that. Do "
    "not imply the Foundation endorses, partners with, or is paid by the provider. Only a tool with foundation_owned true "
    "is the Foundation's own."
)
TOOLS_ASKED_INSTRUCTIONS = (
    "The visitor asked for a tool, so open by answering that directly with the tool, then give the Foundation's guidance "
    "from the results as how to get the most from it (for example, \"Pair it with the Foundation's Week 3 advice to...\"). "
    "If the results hold no Foundation guidance on the topic, the tool alone is the answer."
)
TOOLS_FITS_INSTRUCTIONS = (
    "The visitor did not ask for a tool, so answer from the Foundation's guidance first, then close with the tool as an "
    "optional next step in a separate short paragraph."
)


def assess_quality(resolution, results, errors):
    """Decide whether the question is out of scope, ambiguous, or fine.

    Out of scope: no ontology concept matched, so the question is not about the Foundation. The answer is a refusal
    with no results. Ambiguous: two weaker concept matches are nearly tied and the ontology does not link them, so
    they could conflict. Only then is the person asked a question. Nothing else is a reason to ask: a question
    that matched a concept but found little is answered with what there is, or with a plain "nothing found".
    """
    concepts = resolution.get("matched_concepts") or []
    matches = resolution.get("concept_matches") or []
    reasons = []

    # When the Search App could not be reached nothing is known about the topic, so it is not a refusal either.
    out_of_scope = resolution.get("status") != "unavailable" and not concepts
    if out_of_scope:
        reasons.append("No ontology concept matched: the question is not about the Foundation.")
    elif resolution.get("status") != "unavailable" and not resolution.get("domains"):
        reasons.append("No approved search domain was resolved.")
    if not out_of_scope:
        if not results:
            reasons.append("No usable search results were returned.")
        elif not any(str(x.get("snippet") or "").strip() for x in results):
            reasons.append("Results contain no useful excerpts.")

    # Matches at or above 1.0 are explicit term hits in the query (for example both
    # "Sujeeth Foundation" and "donation" were named), so they are not competing
    # interpretations. Only compare the weaker, fuzzy matches against each other.
    weak = []
    has_strong = False
    for match in matches:
        if not isinstance(match, dict):
            continue
        try:
            confidence = float(match.get("confidence"))
        except (TypeError, ValueError):
            continue
        if confidence >= 1.0:
            has_strong = True
        else:
            weak.append((confidence, match))
    weak.sort(key=lambda pair: pair[0], reverse=True)

    # If the question named something outright ("week 1"), partial matches such as "Week 2" and
    # "Week 3" are noise, not a competing reading. Only look for a tie when nothing was named.
    close_pair = None
    if not has_strong and len(weak) >= 2 and weak[0][0] - weak[1][0] <= 0.10:
        pair_ids = frozenset((weak[0][1].get("concept_id"), weak[1][1].get("concept_id")))
        if pair_ids not in linked_concept_pairs():
            reasons.append("Leading ontology matches are very close.")
            close_pair = (weak[0][1], weak[1][1])

    # A service failure is not a reason to quiz the user about their topic.
    service_degraded = bool(errors)
    all_failed = service_degraded and not results
    needs_clarification = (bool(close_pair) or bool(resolution.get("needs_clarification"))) and not all_failed and not out_of_scope
    question = resolution.get("suggested_question") if resolution.get("needs_clarification") else None

    if needs_clarification and not question:
        first = close_pair[0].get("name", "the first topic")
        second = close_pair[1].get("name", "the second topic")
        question = f"Are you asking about {first} or {second}?"

    if out_of_scope:
        return {
            "out_of_scope": True,
            "message": OUT_OF_SCOPE_MESSAGE,
            "needs_clarification": False,
            "service_degraded": service_degraded,
            "reasons": reasons,
            "suggested_question": None,
            "agent_instructions": OUT_OF_SCOPE_INSTRUCTIONS,
        }

    instructions = RESPONSE_GUARDRAILS_TEXT + " " + (
        "If needs_clarification is true, ask the suggested question before "
        "making a definitive claim. Use ontology context to explain "
        "available concepts. Never guess a domain or search outside "
        "ontology-approved domains. Otherwise answer from the results, reading "
        "pages as described below, and cite their URLs. " + STATS_RULE
    )
    if not results and not service_degraded:
        instructions += NO_RESULTS_INSTRUCTIONS
    instructions += (
        " When the matched concepts include both a skill and the program week that illustrates it "
        "(for example Resume Resource and Week 3), do not ask which one the user meant. Lead with the "
        "guidance, then use the week's agenda as the worked example."
    )
    tools = resolution.get("suggested_tools") or []
    if tools:
        instructions += (
            " suggested_tools are optional tools the student connects or opens themselves. Offer at most one or two, only "
            "those that fit what the visitor asked, never all of them. Write each in one or two plain sentences: its name "
            "as a link, what it does for this task (use `why`), and how to start (use `connect` as written). Add nothing "
            "about what the tool contains or does beyond `why`, and no filler such as \"explore its tools\". "
            + TOOLS_OWNERSHIP_INSTRUCTIONS + " "
            + (TOOLS_ASKED_INSTRUCTIONS if resolution.get("tool_intent") == "asked" else TOOLS_FITS_INSTRUCTIONS)
            + " Treat a tool as an option, never as required or as the whole answer, and do not say that it is optional or that you did not use it. Do not say you used a tool or can run it, and do not describe these rules to the visitor."
        )
    if service_degraded:
        instructions += (
            " One or more search services failed, so results may be incomplete. "
            "Tell the user this and suggest trying again; do not treat missing "
            "results as proof that nothing exists."
        )

    return {
        "out_of_scope": False,
        "needs_clarification": needs_clarification,
        "service_degraded": service_degraded,
        "reasons": reasons,
        "suggested_question": question,
        "agent_instructions": instructions,
        "response_guardrails": RESPONSE_GUARDRAILS,
        **({"suggested_tools": tools} if tools else {}),
    }


# The rule about program statistics, in one place so every response says it the same way.
STATS_RULE = (
    "Quote program statistics (counts, rates, placement or engagement figures) only from a result "
    "whose domain is sujeeth.org (a subdomain such as topics.sujeeth.org counts), and cite its url. "
    "Never quote them from the wiki, third-party pages or your own totals; for those, point the "
    "user to sujeeth.org for current numbers."
)

DOCUMENT_INSTRUCTIONS = "Cite the url. " + STATS_RULE + (
    " If excerpt_only is true, summarize briefly and link to the source."
)

# What to do when a page is cut off. Both the search responses and get_documents say the same thing.
TRUNCATED_INSTRUCTIONS = (
    f"If a document is truncated and the part you need is missing, call get_documents again with "
    f"that url and max_chars {DOCUMENT_MAX_CHARS}. If it is still truncated, say the page is longer "
    f"than what you read and link to it."
)

# Used when a search returns excerpts only. This sits beside the results, which is where the
# agent decides whether to answer or to read a page.
READ_PAGES_INSTRUCTIONS = (
    f"call get_documents once, with the urls of every page you need, before answering, starting "
    f"with a best_bet or spotlight. Read at most {MAX_BATCH_DOCUMENTS} pages per question, and read "
    f"them in one call. Results whose domain is not sujeeth.org are third-party: summarize briefly "
    f"and link instead of reading them. Do not answer program details from an excerpt that does not "
    f"contain them."
)

# Each get_documents call is another model round trip, which is the slowest part of a turn. So the agent answers
# from what it has whenever it can, and reads a page only when the answer needs text the results lack.
FEWER_READS_INSTRUCTIONS = (
    " Answer from the results you have when they cover the question: overviews, what something is, who it is for, "
    "and where to go next are all fine from excerpts, with the link. Read a page only when the answer needs exact "
    "text the results lack (steps, an agenda, a list, dates, wording) or an excerpt is cut off where the answer "
    "should be. Never read a page just to confirm what an excerpt already says."
)

EXCERPT_INSTRUCTIONS = FEWER_READS_INSTRUCTIONS + (
    " Results are excerpts and may stop mid-sentence. When you do need more, "
    + READ_PAGES_INSTRUCTIONS
)

# Used when the wiki results carry their whole page and the other results are excerpts.
WIKI_DOCUMENT_INSTRUCTIONS = (
    " Wiki results are excerpts. Answer from them when they cover the question; call get_documents "
    "only when the excerpt does not contain what you need."
    + FEWER_READS_INSTRUCTIONS + " When you do need more, " + READ_PAGES_INSTRUCTIONS
)

GET_DOCUMENTS_INSTRUCTIONS = DOCUMENT_INSTRUCTIONS + " " + TRUNCATED_INSTRUCTIONS

PRIORITY_INSTRUCTIONS = (
    " Results flagged best_bet or spotlight, and the result with slot pinned, are curated pages. Present them first, "
    "in the order returned. When one fits the question, include it with its link "
    "and one sentence on why it fits. A quick_link result is the page the person asked for (for example a week's "
    "presentation): give its link first."
)

# A spotlight is a story about one volunteer. It is the Foundation's own proof of what mentoring leads to, so the
# agent offers it as an example rather than burying it among the other links.
SPOTLIGHT_INSTRUCTIONS = (
    " A spotlight is the story of one volunteer's career path. When one fits the question, offer it as a "
    "real example: say in one sentence what that person did, and give the link."
)


CITE_AND_STATS = "Cite the url. " + STATS_RULE
CAPABILITY_BOUNDARY_INSTRUCTIONS = RESPONSE_GUARDRAILS_TEXT

# What the agent reads when it lists the tools. They are written for the agent: what each tool is
# for, when to use it, and what to do with what comes back. Implementation detail stays in code comments.
SEARCH_DESCRIPTION = (
    "Search the Sujeeth Foundation website and GitHub wiki together for career guidance and information about "
    "Career Circles. Use this first for the visitor's question. The server matches the question to the Foundation's "
    "ontology of career topics, follows related topics, and searches only approved websites and the wiki. "
    "Each result has a title, url, source (website or wiki) and matched "
    "concepts; results flagged best_bet or spotlight are curated pages. "
    "Every result is an excerpt that can stop mid-sentence; get_documents reads full pages. The response "
    "includes agent_instructions, a suggested_question when two readings of the question could conflict, and "
    "out_of_scope true with a message when the question is not about careers or the Foundation. "
    + (f"more_queries accepts same-topic wording variants (up to {MAX_QUERIES} queries in one search request). " if MAX_QUERIES > 1 and TOPIC_QUERIES != 1 else "")
    + "For separate topics, call this tool separately. A chat client may pass one compact retrieval_context with an "
    "active feeling and career context; the server decides whether it still applies."
)

WEBSITE_SEARCH_DESCRIPTION = (
    "Search only ontology-approved Foundation websites (not the wiki). MCP resolves the query, "
    "generates related queries, and supplies validated concepts and domains. Prefer "
    "search_sujeeth_foundation unless website-only results are needed. Results are excerpts; "
    "get_documents reads full pages."
)

WIKI_SEARCH_DESCRIPTION = (
    "Search only the Foundation's GitHub wiki: mentor, student, donor and partner FAQs, the weekly "
    "agendas for weeks 1 to 6, and essays on the program's ideas. Prefer search_sujeeth_foundation "
    "unless you want wiki pages alone. "
    + "Results are excerpts; get_documents reads full pages."
)

GET_DOCUMENTS_DESCRIPTION = (
    "Read the full text of pages that search results pointed to. Call it only when the results do not "
    "answer the question (steps, an agenda, a list, dates, exact wording, or a result that stops "
    f"mid-sentence). Pass every url you need in one call, at most {MAX_BATCH_DOCUMENTS}, exactly as "
    "the search results returned them. Foundation pages and the wiki return the page text; "
    "third-party pages return only a short excerpt, so link to the source instead of reproducing it. "
    "Each document has status, title, text and truncated (true means more of the page exists). If it is "
    f"truncated and the part you need is missing, call again with that url and max_chars up to "
    f"{DOCUMENT_MAX_CHARS}."
)

SERVER_INSTRUCTIONS = (
    "Knowledge about the Sujeeth Foundation: its Career Circles student mentorship program, mentoring, "
    "volunteering, donating and partnering. Start with search_sujeeth_foundation; it searches the "
    "website and the wiki together"
    + (", and sends the best career-topic wording of the question plus an optional career-contextual feeling query in one search request. " if TOPIC_QUERIES == 1
       else ", and sends several career-topic queries plus an optional career-contextual feeling query together in one search request. " if MAX_QUERIES > 1 else ". ")
    + "Results are excerpts. "
    + f"If the excerpts do not answer the question, call get_documents once with the urls you need "
    f"(at most {MAX_BATCH_DOCUMENTS}). Cite the url for every claim. " + STATS_RULE
    + " " + CAPABILITY_BOUNDARY_INSTRUCTIONS
    + " If a search comes back out_of_scope, reply with its message as written and nothing from "
    "general knowledge. Ask a clarifying question only when the response has needs_clarification true."
)

# ------------------------------------------------------------
# MCP server
# ------------------------------------------------------------

mcp = FastMCP(
    "Career Compass by the Sujeeth Foundation",
    instructions=SERVER_INSTRUCTIONS,
    host=MCP_HOST,
    port=MCP_PORT,
    stateless_http=STATELESS,
    json_response=True,  # a JSON reply, not a text stream: every tool answers once, and Power Platform's test needs JSON
)


def tool_annotations(open_world: bool, title: str | None = None) -> ToolAnnotations:
    """Every tool here only reads. open_world is True when a result can come from a third-party website.
    The Connectors Directory requires every tool to carry a human-readable title."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        openWorldHint=open_world,
    )


def admin_tool(fn):
    """Register a diagnostic or ontology tool only when MCP_ADMIN_TOOLS is on."""
    if not ADMIN_TOOLS:
        return fn
    title = fn.__name__.replace("_", " ").title()
    return mcp.tool(annotations=tool_annotations(open_world=False, title=title))(in_thread(fn))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request):
    """Liveness probe for the hosting platform. Does not call any backend."""
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok"})


OPENAI_APPS_CHALLENGE = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "NZNqvcHzSESkejccTQQmAq6a3JAYYRkZ0ucClCYMBho")


@mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
async def openai_apps_challenge(request):
    """Domain verification for the OpenAI Apps directory. The token is public by design."""
    from starlette.responses import PlainTextResponse
    return PlainTextResponse(OPENAI_APPS_CHALLENGE, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/status", methods=["GET"])
async def status(request):
    """Instance, uptime, memory, CPU, tool-thread load and backend call times, for watch_all.py. Needs the trusted key
    header, so it is not public."""
    import hmac
    from starlette.responses import JSONResponse
    sent = request.headers.get(TRUSTED_KEY_HEADER, "")
    if not TRUSTED_KEY or not hmac.compare_digest(sent.encode(), TRUSTED_KEY.encode()):
        return JSONResponse({"error": "not found"}, status_code=404)
    with _tool_lock:
        in_flight, peak = _tool_state["in_flight"], _tool_state["peak_in_flight"]
    return JSONResponse({
        "status": "ok",
        "process": process_info(),
        "tool_pool": {"threads": TOOL_THREADS, "in_flight": in_flight, "queued": max(0, in_flight - TOOL_THREADS), "peak_in_flight": peak},
        "downstream": downstream_stats(),
        "ontology_resolution": resolution_counts(),
        "ontology_catalog": {**_catalog_counts, "version": ontology_version_key(_ontology_catalog),
                             "age_seconds": (round(time.monotonic() - _ontology_catalog_loaded_at)
                                             if _ontology_catalog_loaded_at is not None else None)},
        "outcome_log": {"enabled": outcome_log.enabled, **outcome_log.stats},
    }, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/", methods=["GET"])
async def root(request):
    """The Azure Functions host pings / to check that a custom handler is running."""
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok", "service": "Sujeeth Foundation MCP", "endpoint": "/mcp"})


@admin_tool
def check_services() -> dict[str, Any]:
    """Check health of all three Azure Function Apps."""
    services = {
        "websearch": (f"{WEBSEARCH_URL}/api/health", WEBSEARCH_KEY),
        "wikisearch": (f"{WIKISEARCH_URL}/api/health", WIKISEARCH_KEY),
        "ontology": (f"{ONTOLOGY_URL}/api/health", ONTOLOGY_KEY),
    }

    output = {}
    for name, (url, key) in services.items():
        try:
            output[name] = get_json(url, key)
        except Exception as exc:
            output[name] = error_result(exc)

    output["all_healthy"] = all(
        name in output
        and "error" not in output[name]
        and output[name].get("status") in {"healthy", "ok"}
        for name in services
    )
    return output


@admin_tool
def resolve_ontology(
    query: str,
    concepts: list[str] | None = None,
    domains: list[str] | None = None,
    purpose: str = "search",
) -> dict[str, Any]:
    """Resolve a query to ontology concepts and approved domains."""
    query = (query or "").strip()
    if not query:
        return {"error": "Please provide a query."}

    try:
        result = post_json(
            f"{WEBSEARCH_URL}/api/domain-resolution",
            {
                "query": query,
                "concepts": concepts or [],
                "domains": domains or [],
                "purpose": purpose,
            },
            WEBSEARCH_KEY,
        )
        result["resolution_summary"] = resolution_summary(result)
        return result
    except Exception as exc:
        return error_result(exc)


@admin_tool
def get_ontology_context(
    concept: str | None = None,
    depth: int = 2,
) -> dict[str, Any]:
    """Get ontology terminology and relationship context for a concept."""
    depth = max(1, min(int(depth), 4))

    try:
        terminology = get_json(
            f"{ONTOLOGY_URL}/api/ontology/terminology",
            ONTOLOGY_KEY,
        )

        result = {"terminology": terminology}

        if concept and concept.strip():
            concept_id = quote(concept.strip().lower(), safe="")
            result["concept"] = concept_id
            result["relationships"] = get_json(
                f"{ONTOLOGY_URL}/api/ontology/concepts/{concept_id}/relationships",
                ONTOLOGY_KEY,
                {"depth": depth},
            )
        else:
            result["classes"] = get_json(
                f"{ONTOLOGY_URL}/api/ontology/classes",
                ONTOLOGY_KEY,
            )
            result["relationships_summary"] = get_json(
                f"{ONTOLOGY_URL}/api/ontology/relationships/summary",
                ONTOLOGY_KEY,
            )

        return result
    except Exception as exc:
        return error_result(exc)


@mcp.tool(description=WEBSITE_SEARCH_DESCRIPTION, annotations=tool_annotations(open_world=True, title="Search Foundation Partner Websites"))
@in_thread
def search_website(
    query: str,
    limit: int = 5,
) -> dict[str, Any]:
    """Resolve the question in MCP, then search approved websites with MCP-derived filters."""
    query = (query or "").strip()
    if not query:
        return {"error": "Please provide a query."}

    try:
        plan = resolve_ontology_plan(query)
        resolution = plan["resolution"]
        concepts, domains = search_concepts(resolution), resolution.get("domains") or []
        if not concepts:
            return {"status": "out_of_scope", "out_of_scope": True, "message": OUT_OF_SCOPE_MESSAGE,
                    "ontology": resolution_summary(resolution), "count": 0, "results": [],
                    "agent_instructions": OUT_OF_SCOPE_INSTRUCTIONS}
        if not domains:
            return {"status": "no_approved_domains_for_concepts", "out_of_scope": False,
                    "ontology": resolution_summary(resolution), "count": 0, "results": [],
                    "agent_instructions": CITE_AND_STATS + EXCERPT_INSTRUCTIONS}
        queries = _clean_queries(query, [q for q in plan.get("queries", []) if q.casefold() != query.casefold()])
        payload = post_json_with_retry(
            f"{WEBSEARCH_URL}/api/search",
            {"query": query, "queries": queries, "concepts": concepts, "domains": domains,
             "ontology_version": resolution.get("ontology_version"), "purpose": "search",
             "limit": max(1, min(int(limit), 5))}, WEBSEARCH_KEY)
        queries = queries[:payload.get("queries_sent") or len(queries)]   # what the search app was last asked, after any retry that shrank it
        items, seen = [], set()
        for item in payload.get("results", []) or []:
            identity = page_identity(item)
            if identity not in seen:
                seen.add(identity)
                items.append(item)
        items = with_quick_link(items, resolution)
        result = {"query": query, "queries": queries, "status": "completed", "resolution": resolution,
                  "concepts": concepts, "domains": domains, "count": len(items), "results": items}
        if isinstance(result, dict) and "agent_instructions" not in result:
            result["agent_instructions"] = CITE_AND_STATS + EXCERPT_INSTRUCTIONS
        return result
    except Exception as exc:
        return error_result(exc)


def run_wiki_search(query, concepts=None, domains=None, also=None):
    """Wiki search for the combined tool. Excerpts only. Returns (payload, error) and never raises."""
    try:
        queries = _clean_queries(query, also or [])
        if len(queries) == 1:
            params = {"q": query, "limit": WIKI_POOL, "full_text": "false",
                      "concepts": ",".join(concepts or []), "domains": ",".join(domains or [])}
            if also:
                params["also"] = " ".join(also)
            return get_json(f"{WIKISEARCH_URL}/api/search", WIKISEARCH_KEY, params), None
        params = {"query": query, "queries": queries, "limit": WIKI_POOL, "full_text": "false",
                  "concepts": concepts or [], "domains": domains or []}
        return post_json_with_retry(f"{WIKISEARCH_URL}/api/search", params, WIKISEARCH_KEY), None
    except Exception as exc:
        return {"results": []}, exc


@mcp.tool(description=WIKI_SEARCH_DESCRIPTION, annotations=tool_annotations(open_world=False, title="Search Foundation Wiki"))
@in_thread
def search_wiki(
    query: str,
    limit: int = 5,
) -> dict[str, Any]:
    """
    Search the Sujeeth Foundation GitHub wiki. Returns short excerpts that can stop
    mid-sentence. To read pages, call get_documents once with their urls.
    MCP resolves the question and generates related queries before the wiki is searched.
    Results contain excerpts. To read pages, call get_documents for selected result URLs.
    """
    query = (query or "").strip()
    if not query:
        return {"error": "Please provide a query."}

    try:
        plan = resolve_ontology_plan(query)
        resolution = plan["resolution"]
        concepts, domains = search_concepts(resolution), resolution.get("domains") or []
        if not concepts:
            return {"status": "out_of_scope", "out_of_scope": True, "message": OUT_OF_SCOPE_MESSAGE,
                    "ontology": resolution_summary(resolution), "count": 0, "results": [],
                    "agent_instructions": OUT_OF_SCOPE_INSTRUCTIONS}
        if not foundation_domain_allowed(resolution, domains):
            return {"query": query, "ontology": resolution_summary(resolution), "count": 0, "results": [],
                    "agent_instructions": CITE_AND_STATS + WIKI_DOCUMENT_INSTRUCTIONS}
        queries = _clean_queries(query, [q for q in plan.get("queries", []) if q.casefold() != query.casefold()])
        if len(queries) == 1:
            params = {"q": query, "limit": max(1, min(int(limit), 10)),
                      "concepts": ",".join(concepts), "domains": ",".join(domains), "full_text": "false"}
            payload = get_json(f"{WIKISEARCH_URL}/api/search", WIKISEARCH_KEY, params)
        else:
            params = {"query": query, "queries": queries, "limit": max(1, min(int(limit), 10)),
                      "concepts": concepts, "domains": domains, "full_text": False}
            payload = post_json_with_retry(f"{WIKISEARCH_URL}/api/search", params, WIKISEARCH_KEY)
            queries = queries[:payload.get("queries_sent") or len(queries)]
        items, seen = [], set()
        for item in drop_excluded_wiki(normalize_results(payload, "wiki")):
            if item.get("source") not in {"wiki", None, ""}:
                continue
            identity = page_identity(item)
            if identity not in seen:
                seen.add(identity)
                items.append(item)
        results = with_quick_link(items[:max(1, min(int(limit), 10))], resolution)
        response = {
            "query": query,
            "queries": queries,
            "ontology": resolution_summary(resolution),
            "count": len(results),
            "results": results,
        }
        response["agent_instructions"] = CITE_AND_STATS + WIKI_DOCUMENT_INSTRUCTIONS
        strip_internal(results)
        return response
    except Exception as exc:
        return error_result(exc)


def foundation_domain_allowed(resolution, domains):
    """True when the wiki belongs in this search: the ontology approved sujeeth.org (or a subdomain) for the question.
    When the Search App could not answer, there is no ontology verdict, so the wiki stays as the fallback."""
    if not WIKI_NEEDS_FOUNDATION_DOMAIN or (resolution or {}).get("status") == "unavailable":
        return True
    return any(str(d).lower().rstrip("/") == "sujeeth.org" or str(d).lower().endswith(".sujeeth.org") for d in domains or [])


_search_cache = {}  # key -> (expires, finished response)
_search_cache_lock = threading.Lock()


def clear_search_cache():
    with _search_cache_lock:
        _search_cache.clear()


def _search_cache_key(query, limit, queries=None, retrieval_context=None):
    # Case and spacing do not change what a search finds, so they must not split the cache.
    variants = tuple(" ".join(q.lower().split()) for q in (queries or []))
    context_key = tuple(sorted((str(key), str(value)) for key, value in (retrieval_context or {}).items()))
    return (" ".join(query.lower().split()), variants, context_key, limit, CONTRACT_VERSION)


def _search_cache_get(key):
    if SEARCH_CACHE_SECONDS <= 0:
        return None
    with _search_cache_lock:
        hit = _search_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return copy.deepcopy(hit[1])
    return None


def _search_cache_put(key, response):
    if SEARCH_CACHE_SECONDS <= 0 or response.get("status") not in ("completed", "out_of_scope"):
        return
    with _search_cache_lock:
        _search_cache[key] = (time.monotonic() + SEARCH_CACHE_SECONDS, copy.deepcopy(response))
        if len(_search_cache) > SEARCH_CACHE_MAX:
            for old in list(_search_cache)[: max(1, SEARCH_CACHE_MAX // 10)]:
                _search_cache.pop(old, None)


_answer_inflight = {}   # answer key -> Future of the website search already running for it on this instance
_answer_inflight_lock = threading.Lock()


def _one_flight(key, fetch):
    """Run fetch() once for every caller that asks for the same key at the same time; the others wait for its answer (or
    its error) instead of sending the search app a second copy. Returns (a copy of the answer, whether this caller joined)."""
    with _answer_inflight_lock:
        running = _answer_inflight.get(key)
        leader = running is None
        if leader:
            running = _answer_inflight[key] = Future()
    if not leader:
        return copy.deepcopy(running.result(timeout=TIMEOUT + 5)), True
    try:
        answer = fetch()
        running.set_result(answer)
        return copy.deepcopy(answer), False
    except BaseException as exc:
        running.set_exception(exc)
        raise
    finally:
        with _answer_inflight_lock:
            _answer_inflight.pop(key, None)


_NO_CATALOG = object()


def best_bet_domains(domains, catalog=_NO_CATALOG):
    """Which of these domains the ontology marks manual_only (they hold hand-added pages, searched as best bets). The search
    app gets this with each request so it never has to ask the ontology app. None when the catalog does not say (an older
    catalog without the field): the search app then looks it up itself, as before."""
    catalog = ontology_catalog() if catalog is _NO_CATALOG else catalog
    rows = [row for row in (catalog or {}).get("domains") or [] if isinstance(row, dict) and row.get("domain")]
    if not rows or not any("manual_only" in row for row in rows):
        return None
    wanted = {str(d).lower() for d in domains or []}
    return sorted({str(row["domain"]).lower() for row in rows if row.get("manual_only") is True
                   and str(row["domain"]).lower() in wanted})


def _queries_to_search(query, queries, plan):
    """The queries actually sent to the search apps: MCP_TOPIC_QUERIES topic wordings (the model's rewrites first, then the
    question, then the rest), plus the plan's feeling query. With MCP_TOPIC_QUERIES 0, every query, as before."""
    if TOPIC_QUERIES <= 0:
        return list(queries)
    plan_queries = ((plan or {}).get("resolution") or {}).get("query_plan") or {}
    norm = lambda text: " ".join(str(text or "").casefold().split())
    feeling = plan_queries.get("feeling_query") if isinstance(plan_queries.get("feeling_query"), str) else None
    rewrites = [q for q in plan_queries.get("topic_queries") or [] if isinstance(q, str) and norm(q) != norm(query)]
    picked, seen = [], {norm(feeling)} if feeling else set()
    for text in rewrites + [query] + list(queries):
        if isinstance(text, str) and text.strip() and norm(text) not in seen:
            seen.add(norm(text))
            picked.append(text.strip())
    return picked[:TOPIC_QUERIES] + ([feeling] if feeling else [])


def _answer_key(query, queries, concepts, domains, resolution, limit):
    """What identifies a website search by its plan. The plan's own queries stand for the question; when the plan adds none
    (an obvious question answered without the model) the question itself is the key, so different questions never collide."""
    own = " ".join(query.lower().split())
    extras = [" ".join(q.lower().split()) for q in queries if " ".join(q.lower().split()) != own]
    return ("answer", resolution.get("ontology_version"), tuple(sorted(concepts)), tuple(sorted(domains)),
            tuple(extras) if extras else (own,), CANDIDATE_POOL, limit)


def _similar_answer(query, limit, retrieval_context, failures, state):
    """The stored website search of the nearest earlier question, if it is close enough for this many failures so far, else
    None. The question is embedded once per search (state holds it); the embedding call is not the search app."""
    if not (ANSWER_FALLBACK_SIMILARITY and answer_store.enabled and plan_embedder.enabled):
        return None
    threshold = ANSWER_FALLBACK_SIMILARITY[min(failures, len(ANSWER_FALLBACK_SIMILARITY)) - 1]
    if "vector" not in state:
        catalog = ontology_catalog()
        key = _ontology_plan_cache_key(query, catalog, clean_retrieval_context(retrieval_context, catalog))
        state["scope"], state["vector"] = (key[1], key[2], key[3]), plan_embedder.embed(query)
    if state["vector"] is None:
        return None
    similarity, near = _nearest_plan(state["scope"], state["vector"])
    if near is None or similarity < threshold or not reusable(near):
        return None
    near_queries = near.get("queries") or []
    resolution = near.get("resolution") or {}
    if not near_queries:
        return None
    near_queries = _queries_to_search(near_queries[0], near_queries, near)
    stored = answer_store.get(_answer_key(near_queries[0], near_queries, search_concepts(resolution),
                                          resolution.get("domains") or [], resolution, limit))
    if stored is None:
        return None
    stored["answer_from_similar"] = round(similarity, 3)
    print(f"answer_fallback sim={similarity:.3f} threshold={threshold:.2f} failures={failures}", file=sys.stderr, flush=True)
    return stored


def _log_outcome(query, response, resolution=None, resolved_by=""):
    """Record what became of a search for the ontology feedback loop. Never raises, never waits on storage."""
    try:
        ontology = response.get("ontology") or {}
        matches = (resolution or {}).get("concept_matches") or []
        confidences = []
        for match in matches:
            try:
                confidences.append(float(match.get("confidence")))
            except (AttributeError, TypeError, ValueError):
                pass
        # The concepts the question itself matched. The plan's matched_concepts also holds the related concepts and feelings
        # frameworks added to the search, which say nothing about what was asked, so go by how each concept was matched.
        direct = [m["concept_id"] for m in matches if isinstance(m, dict) and m.get("concept_id")
                  and m.get("source") in ("azure_model", "ontology_local")]
        concepts = direct if matches else [c for c in (ontology.get("matched_concepts") or []) if isinstance(c, str)]
        outcome_log.record(
            query, classify_outcome(response), concepts=concepts,
            resolved_by=resolved_by, ontology_version=ontology.get("ontology_version") or "",
            result_count=response.get("count") or 0, top_confidence=max(confidences) if confidences else None,
            domains=ontology.get("domains") or [])
    except Exception:
        pass


def search_one(query, limit=None, _plan=None, _request_started=None, _ontology_resolution_ms=None,
               _retrieval_context=None):
    """
    One query: Search Website Search and Wiki Search together using ontology resolution.
    Returns exactly `limit` results (SEARCH_RESULT_COUNT, 6 by default) for an in-scope question: a pinned seat
    (quick link or best bet), a feelings seat, a spotlight seat and a wiki seat when relevant, and web results for the
    rest, from as many different sources as possible (at most MAX_RESULTS_PER_DOMAIN from any one).
    Every result is a short excerpt that can stop mid-sentence. To read pages, call get_documents once with their urls.
    Returns a suggested question only when two readings of the question could conflict. When no concept
    matches, the question is not about the Foundation: the response has out_of_scope true, a message to
    relay, and no results.
    """
    request_started = _request_started if _request_started is not None else time.perf_counter()
    query = (query or "").strip()
    if not query:
        return {"error": "Please provide a query."}

    limit = max(1, min(int(limit or RESULT_COUNT), 20))
    timings = {"cache_hit": False}
    ontology_started = time.perf_counter()
    if _plan is None:
        try:
            _plan = resolve_ontology_plan(query)
        except Exception as exc:
            _plan = {"resolution": {"status": "unavailable", "matched_concepts": [], "domains": []},
                     "queries": [query], "error": exc}
    timings["ontology_resolution_ms"] = (
        _ontology_resolution_ms if _ontology_resolution_ms is not None
        else round((time.perf_counter() - ontology_started) * 1000)
    )
    queries = _clean_queries(query, [q for q in _plan.get("queries", []) if q.casefold() != query.casefold()])
    queries = _queries_to_search(query, queries, _plan)   # the first one leads each search app's request
    cache_key = _search_cache_key(query, limit, queries, _retrieval_context)
    cached = _search_cache_get(cache_key)
    if cached is not None:
        timings = {"cache_hit": True, "ontology_resolution_ms": (
                       _ontology_resolution_ms if _ontology_resolution_ms is not None
                       else round((time.perf_counter() - ontology_started) * 1000)),
                   "query_variants": len(queries), "websearch_ms": None, "wikisearch_ms": None,
                   "tool_response_ready_ms": round((time.perf_counter() - request_started) * 1000)}
        timings["total_ms"] = timings["tool_response_ready_ms"]
        print(f"search_timings_ms {json.dumps(timings)}", file=sys.stderr, flush=True)
        if TIMINGS:
            cached["timings_ms"] = timings
        _log_outcome(query, cached, _plan.get("resolution"), "cache")
        return cached
    timings["query_variants"] = len(queries)
    errors = []

    # MCP's AI model decides relevance, then MCP validates every proposed ID against the ontology and
    # derives approved domains. An unavailable model is a service failure, never an out-of-scope verdict.
    try:
        resolution = _plan["resolution"]
        concepts = search_concepts(resolution)
        domains = resolution.get("domains") or []
        if resolution.get("status") == "unavailable":
            raise _plan.get("error") or RuntimeError("Ontology resolution is unavailable")
    except Exception as exc:
        website = {"results": []}
        resolution = {"status": "unavailable"}
        concepts, domains = [], []
        errors.append({"service": "ontology", **error_result(exc)})
    query_plan = resolution.get("query_plan") or {}
    timings["ontology_resolved_by"] = resolution.get("resolved_by") or "model"
    timings["topic_query_count"] = len(query_plan.get("topic_queries") or queries)
    timings["feeling_query_included"] = bool(query_plan.get("feeling_query"))

    if concepts:
        wiki_pool = ThreadPoolExecutor(max_workers=1)
        sibling_queries = queries[1:]
        def timed_wiki_search():
            began = time.perf_counter()
            value = run_wiki_search(queries[0], concepts, domains, sibling_queries)
            return value, round((time.perf_counter() - began) * 1000)
        wiki_future = wiki_pool.submit(timed_wiki_search)
    else:
        wiki_pool = None
        wiki_future = None

    if concepts and domains:
        web_started = time.perf_counter()
        try:
            answer_key = _answer_key(queries[0], queries, concepts, domains, resolution, limit)

            def fetch_website():
                stored = answer_store.get(answer_key) if answer_store.enabled else None
                if stored is not None:
                    stored["_answer_shared"] = True
                    return stored
                fallback_state = {}
                fresh = post_json_with_retry(
                    f"{WEBSEARCH_URL}/api/search",
                    {"query": queries[0], "queries": queries, "concepts": concepts, "domains": domains,
                     "ontology_version": resolution.get("ontology_version"), "purpose": "search", "limit": CANDIDATE_POOL,
                     **({"best_bet_domains": bets} if (bets := best_bet_domains(domains)) is not None else {})},
                    WEBSEARCH_KEY,
                    on_failure=lambda attempt, exc: _similar_answer(query, limit, _retrieval_context, attempt, fallback_state),
                )
                if fresh.get("answer_from_similar") is None and fresh.get("search_mode") != "keyword_only" \
                        and not fresh.get("partial") and fresh.get("results") \
                        and fresh.get("queries_sent", len(queries)) >= len(queries):   # a shrunk retry is not the plan's answer
                    stages = fresh.pop("_stage_ms", None)          # this search's own timings are not part of the answer
                    answer_store.put(answer_key, fresh)
                    if stages is not None:
                        fresh["_stage_ms"] = stages
                return fresh

            website, joined = _one_flight(answer_key, fetch_website)
            if joined:
                timings["answer_joined"] = True
            if website.pop("_answer_shared", False):
                timings["answer_shared"] = True
            if website.get("answer_from_similar") is not None:
                timings["answer_from_similar"] = website["answer_from_similar"]
            if isinstance(website.get("_stage_ms"), dict):
                timings["websearch_stage_ms"] = website.pop("_stage_ms")
            # MCP's authorization decision remains authoritative; Websearch only reports/filter-searches results.
            website["resolution"] = resolution
        except Exception as exc:
            website = {"results": [], "resolution": resolution}
            errors.append({"service": "websearch", **error_result(exc)})
        timings["websearch_ms"] = round((time.perf_counter() - web_started) * 1000)
    else:
        timings["websearch_ms"] = None
        website = {"results": [], "status": "no_ontology_concept_match" if not concepts else "no_approved_domains_for_concepts",
                   "resolution": resolution}
    if wiki_future:
        wiki_wait_started = time.perf_counter()
        try:
            (wiki, wiki_error), wiki_elapsed = wiki_future.result()
            timings["wikisearch_ms"] = wiki_elapsed
        finally:
            wiki_pool.shutdown(wait=False)
        timings["wiki_wait_ms"] = round((time.perf_counter() - wiki_wait_started) * 1000)
    else:
        wiki, wiki_error = {"results": []}, None
        timings["wikisearch_ms"] = None
        timings["wiki_wait_ms"] = None
    if not foundation_domain_allowed(resolution, domains):
        wiki, wiki_error = {"results": []}, None   # sujeeth.org is not an appropriate source for this question
    if wiki_error is not None:
        errors.append({"service": "wikisearch", **error_result(wiki_error)})
    processing_started = time.perf_counter()
    wiki_items = drop_excluded_wiki([
        item for item in normalize_results(wiki, "wiki")
        if item.get("source") in {"wiki", None, ""}
    ])
    results, slots = assemble_results(
        wiki_items, normalize_results(website, "website"), resolution, ontology_catalog(), limit
    )
    quality = assess_quality(resolution, results, errors)
    out_of_scope = quality["out_of_scope"]
    if out_of_scope:
        # Nothing in the ontology matched, so the wiki keyword hits are noise too: return no results at all.
        results, slots = [], {name: 0 for name in SLOT_ORDER}
    best_bet_count = sum(1 for x in results if x.get("best_bet"))
    spotlight_count = sum(1 for x in results if x.get("spotlight"))
    if slots.get("pinned") or best_bet_count or spotlight_count:
        quality["agent_instructions"] += PRIORITY_INSTRUCTIONS
    if website.get("answer_from_similar") is not None and not out_of_scope:
        quality["agent_instructions"] += SIMILAR_ANSWER_INSTRUCTIONS
    if spotlight_count:
        quality["agent_instructions"] += SPOTLIGHT_INSTRUCTIONS

    timings["result_processing_ms"] = round((time.perf_counter() - processing_started) * 1000)
    if not out_of_scope:
        quality["agent_instructions"] += EXCERPT_INSTRUCTIONS
    strip_internal(results)
    slim_results(results)
    response = {
        "query": query,
        "queries": queries,
        "status": "out_of_scope" if out_of_scope else "partial" if errors else "completed",
        "ontology": resolution_summary(resolution),
        # "count" is what this response returns. The candidates are what each source found before
        # the best results were chosen across sources, so they are usually larger.
        "retrieval": {
            "website_status": website.get("status"),
            "website_candidates": len(website.get("results", []) or []),
            "wiki_candidates": len(wiki_items),
            "search_mode": website.get("search_mode"),
            **({"answer_from_similar": website["answer_from_similar"]} if website.get("answer_from_similar") is not None else {}),
            "query_plan": resolution.get("query_plan", {"topic_queries": queries, "feeling_query": None}),
            **({"domains": website.get("domains", domains)} if VERBOSE_ONTOLOGY else {}),
        },
        "count": len(results),
        "best_bet_count": best_bet_count,
        "spotlight_count": spotlight_count,
        "contract": {"version": CONTRACT_VERSION, "slots": slots},
        "results": results,
        "service_errors": errors,
        "response_guardrails": RESPONSE_GUARDRAILS,
        **quality,
    }
    timings["tool_response_ready_ms"] = round((time.perf_counter() - request_started) * 1000)
    timings["total_ms"] = timings["tool_response_ready_ms"]
    if TIMINGS:
        response["timings_ms"] = timings
    _search_cache_put(cache_key, response)
    _log_outcome(query, response, resolution, timings.get("ontology_resolved_by") or "")
    print(f"search_timings_ms {json.dumps(timings)}", file=sys.stderr, flush=True)
    return response


def _clean_queries(query, more_queries):
    """The first query and the extra ones, trimmed, without repeats, at most MAX_QUERIES in all."""
    queries, seen = [], set()
    for text in [query] + [q for q in (more_queries or []) if isinstance(q, str)]:
        text = (text or "").strip()
        key = " ".join(text.lower().split())
        if key and key not in seen:
            seen.add(key)
            queries.append(text)
    return queries[:MAX_QUERIES]


@mcp.tool(description=SEARCH_DESCRIPTION, annotations=tool_annotations(open_world=True, title="Search the Sujeeth Foundation"), structured_output=(REPLY_FORMAT == "both"))
@in_thread
def search_sujeeth_foundation(
    query: str,
    limit: int | None = None,
    more_queries: list[str] | None = None,
    retrieval_context: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve once, then send the query and same-topic variants in one request to each search service.

    Page text is not fetched by this tool. `retrieval_context` is optional, compact chat state with
    `feeling`, `career_context`, and `source`; MCP validates it and decides whether it belongs in retrieval.
    The chat agent can call get_documents for selected results when their excerpts are not enough.
    Separate topics should use separate tool calls.
    """
    request_started = time.perf_counter()
    query = (query or "").strip()
    if not query:
        return {"error": "Please provide a query."}
    ontology_started = time.perf_counter()
    try:
        plan = (resolve_ontology_plan(query, retrieval_context=retrieval_context)
                if retrieval_context is not None else resolve_ontology_plan(query))
    except Exception as exc:
        plan = {"resolution": {"status": "unavailable", "matched_concepts": [], "domains": []},
                "queries": [query], "error": exc}
    ontology_resolution_ms = round((time.perf_counter() - ontology_started) * 1000)
    extras = more_queries if isinstance(more_queries, list) else []
    variants = _clean_queries(query, [
        q for q in plan.get("queries", []) if isinstance(q, str) and q.casefold() != query.casefold()
    ] + extras)
    plan = {**plan, "queries": variants}
    response = search_one(
        query, limit,
        _plan=plan,
        _request_started=request_started,
        _ontology_resolution_ms=ontology_resolution_ms,
        _retrieval_context=retrieval_context,
    )
    return response


def looks_like_wiki(url, chunk_id, source):
    if source:
        return str(source).strip().lower() == "wiki"
    if url and "github.com" in str(url).lower() and "/wiki/" in str(url).lower():
        return True
    return bool(chunk_id and str(chunk_id).lower().endswith(".md"))


def _fetch_document(url=None, chunk_id=None, source=None, neighbors=1, max_chars=6000):
    """Fetch one document from Wiki Search or Website Search. Raises on failure."""
    max_chars = max(500, min(int(max_chars), 20000))
    if looks_like_wiki(url, chunk_id, source):
        return post_json(
            f"{WIKISEARCH_URL}/api/document",
            {"url": url, "path": chunk_id, "max_chars": max_chars},
            WIKISEARCH_KEY,
        )
    return post_json_with_retry(
        f"{WEBSEARCH_URL}/api/document",
        {
            "url": url,
            "chunk_id": chunk_id,
            "neighbors": max(0, min(int(neighbors), 3)),
            "max_chars": max_chars,
        },
        WEBSEARCH_KEY,
    )


_document_cache = {}  # url -> (expires, result read at DOCUMENT_MAX_CHARS)
_document_cache_lock = threading.Lock()


def fit_document(result, max_chars, cached=False):
    """A copy of a page read, cut to max_chars. truncated is true when text was cut here or by the search app."""
    out = dict(result)
    text = out.get("text")
    if isinstance(text, str) and len(text) > max_chars:
        out["total_chars"] = out.get("total_chars", len(text))
        out["text"] = text[:max_chars]
        out["truncated"] = True
    out["_cached"] = cached
    return out


def fetch_document(url=None, chunk_id=None, source=None, neighbors=1, max_chars=6000, refresh=False):
    """Fetch one document, reusing a recent copy of a whole-page read. Raises on failure.

    A page is read once at the largest size and kept by url, so a repeat read of the same page
    is served from memory whatever max_chars it asks for (a read at a larger size would otherwise
    miss the cache and fetch the page again). Only reads by url are kept. A read by chunk_id
    returns a passage with its neighbors, which depends on the arguments, so it always goes to
    the search apps. Failures are never kept. The result's _cached key says whether memory
    answered; callers that return the result to the agent leave it out.
    """
    if DOCUMENT_CACHE_SECONDS <= 0 or chunk_id or not url:
        return _fetch_document(url, chunk_id, source, neighbors, max_chars)
    key = str(url).strip().lower().rstrip("/")
    want = max(500, min(int(max_chars), DOCUMENT_MAX_CHARS))
    now = time.monotonic()
    with _document_cache_lock:
        hit = _document_cache.get(key)
    if hit and hit[0] > now and not refresh:
        return fit_document(hit[1], want, cached=True)
    result = _fetch_document(url, chunk_id, source, neighbors, DOCUMENT_MAX_CHARS)
    if not isinstance(result, dict):
        return result
    if result.get("text") and not result.get("error"):
        with _document_cache_lock:
            _document_cache[key] = (now + DOCUMENT_CACHE_SECONDS, dict(result))
            if len(_document_cache) > DOCUMENT_CACHE_MAX:
                for old in list(_document_cache)[: max(1, DOCUMENT_CACHE_MAX // 10)]:
                    _document_cache.pop(old, None)
    return fit_document(result, want)


def explain_fetch_error(exc):
    """A short, user-safe reason a page could not be read."""
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        if status == 404:
            return "That document was not found. Use a url from a search result."
        if status == 403:
            return "That document is not available through this server."
    return error_result(exc).get("error", "Could not read the document.")


@mcp.tool(description=GET_DOCUMENTS_DESCRIPTION, annotations=tool_annotations(open_world=True, title="Read Full Pages"), structured_output=(REPLY_FORMAT == "both"))
@in_thread
def get_documents(urls: list[str], max_chars: int = DOCUMENT_DEFAULT_CHARS) -> dict[str, Any]:
    """Read the full text of the pages behind search results. The agent-facing description is GET_DOCUMENTS_DESCRIPTION."""
    seen, wanted = set(), []
    for raw in urls or []:
        url = str(raw or "").strip()
        key = url.lower().rstrip("/")
        if url and key not in seen:
            seen.add(key)
            wanted.append(url)
    if not wanted:
        return {"error": "Provide at least one url from a search result."}
    skipped = wanted[MAX_BATCH_DOCUMENTS:]
    wanted = wanted[:MAX_BATCH_DOCUMENTS]
    max_chars = max(500, min(int(max_chars), DOCUMENT_MAX_CHARS))

    def read(url):
        began = time.perf_counter()
        cached = False
        try:
            doc = fetch_document(url, None, None, 1, max_chars)
            cached = bool(doc.get("_cached"))
            item = {"url": url, "status": "ok"}
            for key in ("title", "source", "domain", "text", "total_chars", "truncated", "excerpt_only", "note"):
                if doc.get(key) is not None:
                    item[key] = doc[key]
        except Exception as exc:
            item = {"url": url, "status": "error", "error": explain_fetch_error(exc)}
        return item, round((time.perf_counter() - began) * 1000), cached

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        reads = list(pool.map(read, wanted))
    total_ms = round((time.perf_counter() - started) * 1000)
    documents = [item for item, _, _ in reads]
    # The log line always says what each read cost and whether memory answered it. The agent
    # sees those numbers only when SEARCH_TIMINGS is on: they are diagnostics, not content.
    print(f"get_documents_ms {json.dumps({'total': total_ms, 'each': [ms for _, ms, _ in reads], 'cached': [c for _, _, c in reads]})}",
          file=sys.stderr, flush=True)
    if TIMINGS:
        for item, ms, cached in reads:
            item["ms"], item["cached"] = ms, cached

    response = {
        "count": len(documents),
        "documents": documents,
        "agent_instructions": RESPONSE_GUARDRAILS_TEXT + " " + GET_DOCUMENTS_INSTRUCTIONS,
        "response_guardrails": RESPONSE_GUARDRAILS,
    }
    if skipped:
        response["not_read"] = skipped
        response["note"] = (f"Only the first {MAX_BATCH_DOCUMENTS} urls were read. Read the others in "
                            f"a separate call only if you still need them.")
    return response


def is_foundation_page(item):
    """True for the Foundation's own pages and the wiki; third-party pages are never warmed."""
    domain = str(item.get("domain") or "").lower()
    return item.get("source") == "wiki" or domain == "sujeeth.org" or domain.endswith(".sujeeth.org")


def warm_cache_once():
    """Run the warm-up questions and read the Foundation pages they find. Never raises."""
    began = time.perf_counter()
    seen, pages, failures = set(), 0, 0
    for query in WARMUP_QUERIES:
        try:
            found = search_sujeeth_foundation.sync(query)  # same arguments as the agent, so the search cache gets the entry it will ask for
            targets = []
            for item in found.get("results", []) or []:
                url = str(item.get("url") or "").strip()
                key = url.lower().rstrip("/")
                if not url or key in seen or not is_foundation_page(item):
                    continue
                seen.add(key)
                targets.append((url, item.get("source")))
                if len(targets) >= WARMUP_PAGES_PER_QUERY:
                    break
            if targets:
                with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                    list(pool.map(
                        lambda t: fetch_document(t[0], None, t[1], 1, 6000, refresh=True), targets))
                pages += len(targets)
        except Exception as exc:
            failures += 1
            print(f"warmup_failed query={query!r} error={type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
    print(f"warmup_done {json.dumps({'queries': len(WARMUP_QUERIES), 'pages': pages, 'failed_queries': failures, 'seconds': round(time.perf_counter() - began, 1)})}",
          file=sys.stderr, flush=True)


def warm_loop():
    time.sleep(WARMUP_DELAY_SECONDS)  # let the server start answering first
    while True:
        warm_cache_once()
        if WARMUP_INTERVAL_SECONDS <= 0:
            return
        time.sleep(WARMUP_INTERVAL_SECONDS)


def start_warmup():
    """Start the background warm-up. It does nothing when the page cache is off."""
    if not (WARMUP_ENABLED and WARMUP_QUERIES and DOCUMENT_CACHE_SECONDS > 0):
        return False
    if 0 < DOCUMENT_CACHE_SECONDS <= WARMUP_INTERVAL_SECONDS:
        print("warmup_note WARMUP_INTERVAL_SECONDS is not shorter than DOCUMENT_CACHE_SECONDS, "
              "so warmed pages will expire between refreshes.", file=sys.stderr, flush=True)
    threading.Thread(target=warm_loop, name="cache-warmup", daemon=True).start()
    return True


if REST_API:
    register_rest_api(mcp, REST_PREFIX, server_url=PUBLIC_URL)  # after every tool, before streamable_http_app() below builds the routes


if __name__ == "__main__":
    import uvicorn

    print("Starting Sujeeth Foundation MCP Server")
    print(f"Website Search: {WEBSEARCH_URL}")
    print(f"Wiki Search: {WIKISEARCH_URL}")
    print(f"Ontology: {ONTOLOGY_URL}")
    print(f"Admin tools: {'on' if ADMIN_TOOLS else 'off'} | stateless: {STATELESS} | "
          f"rate limits per minute: per-IP {RATE_LIMIT_PER_IP}, trusted per-IP {RATE_LIMIT_TRUSTED_PER_IP}, "
          f"global {RATE_LIMIT_GLOBAL} | trusted key: {'on' if TRUSTED_KEY else 'off'} | API keys: {len(API_KEYS)} | tool threads: {TOOL_THREADS}")
    print(f"MCP endpoint: http://{MCP_HOST}:{MCP_PORT}/mcp")
    if REST_API:
        print(f"REST endpoint: http://{MCP_HOST}:{MCP_PORT}{REST_PREFIX}/tools (OpenAPI at {REST_PREFIX}/openapi.json)")

    if start_warmup():
        print(f"Warm-up: {len(WARMUP_QUERIES)} questions, first run in {WARMUP_DELAY_SECONDS}s, "
              f"then every {WARMUP_INTERVAL_SECONDS}s" if WARMUP_INTERVAL_SECONDS else
              f"Warm-up: {len(WARMUP_QUERIES)} questions at start only")

    # Inside the rate limiter, so guesses at a key are limited too.
    app = ApiKeyMiddleware(McpGetMiddleware(mcp.streamable_http_app(), enabled=STATELESS), API_KEYS)
    if RATE_LIMIT_PER_IP or RATE_LIMIT_GLOBAL or RATE_LIMIT_TRUSTED_PER_IP:
        trusted = TrustedRanges(TRUSTED_RANGES, TRUSTED_RANGE_URLS, TRUSTED_REFRESH_SECONDS)
        trusted.start()  # reads the provider manifests in the background
        app = RateLimitMiddleware(
            app, RATE_LIMIT_PER_IP, RATE_LIMIT_GLOBAL,
            trusted=trusted, trusted_per_ip=RATE_LIMIT_TRUSTED_PER_IP,
            trusted_key=TRUSTED_KEY, key_header=TRUSTED_KEY_HEADER,
            trusted_agents=TRUSTED_USER_AGENTS or None,
            api_keys=API_KEYS,
        )
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level="info")
