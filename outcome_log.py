"""An anonymous log of what happened to each question, so the ontology can be improved from real traffic.

Each search records one small row: the question (redacted), what became of it (answered, asked to clarify, out of scope,
no good results, or a service failure), the concepts it matched, and the ontology version. Nothing identifies the person:
no user, session or address is stored, and questions over MAX_QUESTION_CHARS (usually pasted text such as a resume) are not
stored at all. Rows expire after MCP_OUTCOME_LOG_DAYS (default 90) and are swept like the plan and answer tables.

Writes happen on a background thread after the reply is built, so a slow or failing table never delays or breaks a search.
Every outcome is also counted, per instance, day and ontology version, so a rate always has the real number of questions
under it even though most answered questions are only sampled into the log, and a change to the ontology can be seen in
the rate once it is live. A weekly job in the ontology repo (tools/ontology_miner.py) reads these tables: the names and
fields below are the contract with it, so change them only together with it.

Off when there is no storage connection or MCP_OUTCOME_LOG_DAYS is 0.
"""
import hashlib
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from plan_store import SweepMixin, sweep_expired

MAX_QUESTION_CHARS = 300
MAX_PENDING_WRITES = 100
COUNT_FLUSH_SECONDS = 60
SWEEP_INTERVAL_SECONDS = 6 * 3600

CONFIDENT = "matched_confident"
LOW_CONFIDENCE = "matched_low_conf"
OUT_OF_SCOPE = "out_of_scope"
NO_GOOD_RESULTS = "no_good_results"
SERVICE_ERROR = "service_error"
OUTCOMES = (CONFIDENT, LOW_CONFIDENCE, OUT_OF_SCOPE, NO_GOOD_RESULTS, SERVICE_ERROR)

# The contract with the weekly miner. tests/test_outcome_log.py pins these shapes here, and the ontology repo's
# tests/test_outcome_log_contract.py checks the miner against them, so a change on one side fails the other's tests.
MISS_OUTCOMES = (LOW_CONFIDENCE, OUT_OF_SCOPE, NO_GOOD_RESULTS)   # what an ontology gap can explain; never a service error
# A question row: `concepts` are the concepts the question itself matched (by the model or the local matcher), not the
# related concepts or feelings frameworks added to the search; `resolved_by` is "ontology" (local matcher), "model" or "cache".
ROW_FIELDS = ("PartitionKey", "RowKey", "question", "outcome", "concepts", "resolved_by", "ontology_version", "results",
              "domains", "ts")
OPTIONAL_ROW_FIELDS = ("top_confidence",)
# A count row: one instance's running count of one outcome under one ontology version on one UTC day (the PartitionKey).
COUNT_FIELDS = ("PartitionKey", "RowKey", "outcome", "ontology_version", "n", "ts")

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_PHONE = re.compile(r"(?<!\w)\+?\(?\d[\d\s().-]{7,}\d(?!\w)")
_LONG_NUMBER = re.compile(r"\d{6,}")


def normalize(text):
    return " ".join(str(text or "").casefold().split())


def redact(text):
    """The question without anything that identifies a person: emails, links, phone numbers and long numbers."""
    text = _EMAIL.sub("[email]", text)
    text = _URL.sub("[url]", text)
    text = _PHONE.sub("[phone]", text)
    return _LONG_NUMBER.sub("[number]", text)


def count_key(outcome, instance, version):
    """The row key of one instance's count of an outcome under an ontology version (keys cannot hold / \\ # ?)."""
    return f"{outcome}-{instance}-{re.sub(r'[^A-Za-z0-9.]+', '_', str(version or '')) or 'none'}"


def classify(response):
    """What became of a search, from the response search_one built."""
    if response.get("out_of_scope") or response.get("status") == "out_of_scope":
        return OUT_OF_SCOPE
    count = int(response.get("count") or 0)
    if response.get("service_degraded") and count == 0:
        return SERVICE_ERROR   # a failed service is not a gap in the ontology
    if response.get("needs_clarification"):
        return LOW_CONFIDENCE
    if count == 0:
        return NO_GOOD_RESULTS
    return CONFIDENT


class OutcomeLog(SweepMixin):
    def __init__(self, connection, table_name, days, sample_confident=0.02, max_rows_per_day=5000, timeout=1.0,
                 cooldown=30.0, table=None, counts_table=None, instance_id=None, rng=random.random, clock=time.time):
        self._connection, self._name, self._ttl = connection, table_name, int(days) * 86400
        self._sample, self._max_rows, self._timeout, self._cooldown = sample_confident, max_rows_per_day, timeout, cooldown
        self._table, self._counts_table, self._rng, self._clock = table, counts_table, rng, clock
        self._instance = instance_id or uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self._down_until, self._pending, self._writer = 0.0, 0, None
        self._day, self._day_rows = "", 0
        self._counts, self._dirty, self._next_flush = {}, set(), 0.0
        self.stats = {"logged": 0, "sampled_out": 0, "too_long": 0, "capped": 0, "dropped": 0, "errors": 0, "skipped": 0,
                      "counts_flushed": 0}

    @property
    def enabled(self):
        return self._ttl > 0 and bool(self._table is not None or self._connection)

    def _tables(self):
        if self._table is None:
            from azure.core.exceptions import ResourceExistsError
            from azure.data.tables import TableServiceClient
            service = TableServiceClient.from_connection_string(
                self._connection, connection_timeout=self._timeout, read_timeout=self._timeout, retry_total=1)
            tables = []
            for name in (self._name, self._name + "counts"):
                table = service.get_table_client(name)
                try:
                    table.create_table()
                except ResourceExistsError:
                    pass
                tables.append(table)
            self._table, self._counts_table = tables
        return self._table, self._counts_table

    def _client(self):
        return self._tables()[0]

    def _fail(self):
        with self._lock:
            self.stats["errors"] += 1
            self._down_until = time.monotonic() + self._cooldown

    def _today(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%d")

    def record(self, question, outcome, concepts=(), resolved_by="", ontology_version="", result_count=0,
               top_confidence=None, domains=()):
        """Count this outcome and, when it qualifies, queue a row for it. Never raises and never waits on storage."""
        try:
            self._record(question, outcome, concepts, resolved_by, ontology_version, result_count, top_confidence, domains)
        except Exception:
            with self._lock:
                self.stats["errors"] += 1

    def _record(self, question, outcome, concepts, resolved_by, ontology_version, result_count, top_confidence, domains):
        if not self.enabled:
            return
        day = self._today()
        with self._lock:
            key = (day, outcome, str(ontology_version or ""))
            self._counts[key] = self._counts.get(key, 0) + 1
            self._dirty.add(key)
            if day != self._day:
                self._day, self._day_rows = day, 0
            self._ensure_writer()
        self._maybe_flush_counts()
        if outcome == CONFIDENT and self._rng() >= self._sample:
            with self._lock:
                self.stats["sampled_out"] += 1
            return
        text = " ".join(str(question or "").split())
        if not text or len(text) > MAX_QUESTION_CHARS:
            with self._lock:
                self.stats["too_long"] += 1
            return
        with self._lock:
            if self._day_rows >= self._max_rows:
                self.stats["capped"] += 1
                return
            if self._pending >= MAX_PENDING_WRITES:
                self.stats["dropped"] += 1
                return
            if time.monotonic() < self._down_until:
                self.stats["skipped"] += 1
                return
            self._day_rows += 1
            self._pending += 1
        question_norm = normalize(redact(text))
        digest = hashlib.sha256(question_norm.encode("utf-8")).hexdigest()[:24]
        entity = {
            "PartitionKey": day,
            "RowKey": f"{digest}-{uuid.uuid4().hex[:8]}",
            "question": question_norm,
            "outcome": outcome,
            "concepts": ",".join(str(c) for c in list(concepts or [])[:12])[:500],
            "resolved_by": str(resolved_by or ""),
            "ontology_version": str(ontology_version or ""),
            "results": int(result_count or 0),
            "domains": ",".join(str(d) for d in list(domains or [])[:12])[:500],
            "ts": int(self._clock()),
        }
        if top_confidence is not None:
            try:
                entity["top_confidence"] = float(top_confidence)
            except (TypeError, ValueError):
                pass
        with self._lock:
            self._ensure_writer()
        self._writer.submit(self._write_row, entity)
        self._maybe_sweep(self._writer)

    def _ensure_writer(self):
        if self._writer is None:
            self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="outcome-log")

    def _write_row(self, entity):
        try:
            self._tables()[0].create_entity(entity)
            with self._lock:
                self.stats["logged"] += 1
        except Exception:
            self._fail()
        finally:
            with self._lock:
                self._pending -= 1

    def _maybe_flush_counts(self):
        now = time.monotonic()
        with self._lock:
            if now < self._next_flush or not self._dirty or now < self._down_until:
                return
            self._next_flush = now + COUNT_FLUSH_SECONDS
            dirty = {key: self._counts[key] for key in self._dirty}
            self._dirty.clear()
        with self._lock:
            self._ensure_writer()
        self._writer.submit(self._flush_counts, dirty)

    def _flush_counts(self, dirty):
        """One row per instance, day, outcome and ontology version holding that instance's running count, so no two
        writers share a row (Table Storage cannot increment atomically). A reader adds the rows up."""
        try:
            counts = self._tables()[1]
            for (day, outcome, version), number in dirty.items():
                counts.upsert_entity({"PartitionKey": day, "RowKey": count_key(outcome, self._instance, version),
                                      "outcome": outcome, "ontology_version": version, "n": int(number),
                                      "ts": int(self._clock())}, mode="replace")
            with self._lock:
                self.stats["counts_flushed"] += len(dirty)
        except Exception:
            with self._lock:
                self._dirty.update(dirty)   # try these again at the next flush
            self._fail()

    def _sweep_now(self):
        try:
            removed = 0
            for table in self._tables():
                removed += sweep_expired(table, self._ttl)
            self.stats["swept"] = self.stats.get("swept", 0) + removed
        except Exception:
            self.stats["sweep_errors"] = self.stats.get("sweep_errors", 0) + 1
