"""Per-request API logging, stored in Azure Cosmos DB.

Every API call produces one JSON record, written twice under the same ``id``:
first as ``IN_PROGRESS`` the moment the call arrives (``_build_start_record``),
then replaced by the finished record when the response is back
(``_build_record``). Both writes are queued in memory and sent by a background
task to the ``api_logs`` container of the app's own Cosmos database, so the
call itself never waits for the database. A call that never finishes (crash,
hang) stays ``IN_PROGRESS``. Each document carries an extra
``bucket`` field (``<ENVIRONMENT>:<yyyy-MM-dd-HH>``), the partition key, which
spreads writes over hourly partitions. Documents expire by themselves after
``LOG_RETENTION_DAYS`` (container-level TTL). The same container holds one
never-expiring counter document per environment, the source of the sequential
request IDs (see ``RequestIdSequence``).

Design rules:
  * Logging must never slow down or break an API call. Capturing is cheap, the
    database write happens off the request path, and any failure is swallowed
    (with a throttled warning on the normal ``pms`` logger).
  * Request/response bodies can contain personal data and tokens. They are
    redacted and size-capped before they leave the process, and the login
    endpoints' bodies are never stored (see ``_SENSITIVE_PATHS``).
  * With API_LOG_ENABLED=false (or if the container can't be set up) nothing is
    stored; the middleware still assigns a request ID and writes one access-log
    line.
"""

import asyncio
import json
import logging
import os
import re
import time
import traceback
import uuid
from collections import OrderedDict, deque
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Set

logger = logging.getLogger("pms")

ENVIRONMENT = os.environ.get("ENVIRONMENT", "development").strip() or "development"
API_LOG_ENABLED = os.environ.get("API_LOG_ENABLED", "true").strip().lower() != "false"
LOG_CONTAINER = os.environ.get("LOG_CONTAINER", "api_logs").strip() or "api_logs"
LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "30"))
LOG_BODY_MAX_BYTES = int(os.environ.get("LOG_BODY_MAX_BYTES", "10240"))  # most stored per body
# Most of a body that is read at all. A JSON body bigger than LOG_BODY_MAX_BYTES but
# smaller than this is shortened to fit (still real JSON); bigger is not stored.
LOG_BODY_PARSE_MAX_BYTES = max(LOG_BODY_MAX_BYTES, int(os.environ.get("LOG_BODY_PARSE_MAX_BYTES", "1048576")))
LOG_FLUSH_SECONDS = float(os.environ.get("LOG_FLUSH_SECONDS", "5"))
# Request IDs are handed out from numbered blocks this big (see RequestIdSequence).
REQUEST_ID_BLOCK_SIZE = max(1, int(os.environ.get("REQUEST_ID_BLOCK_SIZE", "50")))

_BATCH_RECORDS = 100  # flush early once this many records are waiting
_MAX_PENDING = 2000  # memory cap if the database is down; oldest records drop first
_WRITE_CONCURRENCY = 10  # simultaneous upserts per flush
_TRACEBACK_MAX_CHARS = 8000

# Only what the search tool and the portal queries filter on is indexed. Leaving
# the (large) raw bodies and error details out of the index is what keeps each
# write cheap. Applied only when the container is first created.
_INDEXING_POLICY = {
    "indexingMode": "consistent",
    "automatic": True,
    "includedPaths": [
        {"path": f"/{name}/?"}
        for name in ("request_id", "timestamp", "request_time", "status", "status_code", "user_id", "api_endpoint", "environment")
    ],
    "excludedPaths": [{"path": "/*"}],
}

# Not worth logging (noise or no information).
_SKIP_PATHS = {"/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
# Bodies on these endpoints carry credentials (Microsoft ID token in, our JWT out).
_SENSITIVE_PATHS = {"/login/microsoft"}

_SENSITIVE_NAME = (
    r"[A-Za-z0-9_\-]*(?:password|passwd|secret|token|authorization|api[_-]?key|"
    r"cookie|credential|jwt|connection[_-]?string)[A-Za-z0-9_\-]*"
)
_SENSITIVE_NAME_RE = re.compile(_SENSITIVE_NAME, re.IGNORECASE)
# "name": "value" inside JSON text (also works on truncated JSON).
_JSON_SECRET_RE = re.compile(
    r'("(?:[^"\\]|\\.)*(?:password|passwd|secret|token|authorization|api[_-]?key|'
    r'cookie|credential|jwt|connection[_-]?string)(?:[^"\\]|\\.)*"\s*:\s*)"(?:[^"\\]|\\.)*"',
    re.IGNORECASE,
)
# name=value inside form bodies / query strings.
_FORM_SECRET_RE = re.compile(
    r"(\b" + _SENSITIVE_NAME + r"=)[^&\s]*",
    re.IGNORECASE,
)
_SUCCESS_FALSE_RE = re.compile(r'"success"\s*:\s*false', re.IGNORECASE)
_MASK = "***"
_TRUNCATED_MARK = "...[truncated]"


# --- Per-request context -------------------------------------------------------
# A mutable dict per request, so code anywhere in the request (including sync
# endpoints run in the threadpool) can attach the user and notes to the record.
_request_ctx: ContextVar[Optional[Dict[str, Any]]] = ContextVar("pms_request_ctx", default=None)


def get_request_id() -> Optional[str]:
    ctx = _request_ctx.get()
    return ctx["request_id"] if ctx else None


def _role_name(is_hr: bool, is_cdo: bool) -> str:
    if is_hr and is_cdo:
        return "HR+CDO"
    if is_hr:
        return "HR"
    if is_cdo:
        return "CDO"
    return "Employee"


def set_log_user(email: Optional[str], *, is_hr: bool = False, is_cdo: bool = False) -> None:
    """Attach the caller to this request's log record (no-op outside a request)."""
    ctx = _request_ctx.get()
    if ctx is not None and email:
        ctx["user_id"] = email
        ctx["user_role"] = _role_name(is_hr, is_cdo)


def log_note(message: str) -> None:
    """Add a human-readable note to this request's record ``message``."""
    ctx = _request_ctx.get()
    if ctx is not None and message and len(ctx["notes"]) < 20:
        ctx["notes"].append(str(message)[:300])


# --- Redaction -------------------------------------------------------------------
def _mask_obj(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (_MASK if isinstance(k, str) and _SENSITIVE_NAME_RE.fullmatch(k) else _mask_obj(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask_obj(v) for v in value]
    return value


def _truncate(text: str, limit: int = LOG_BODY_MAX_BYTES) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + _TRUNCATED_MARK


def _redact_text(text: str, content_type: str, complete: bool) -> str:
    """Mask secrets in a body. JSON that arrived whole is parsed and masked by
    key; anything else (truncated JSON, form data, plain text) falls back to
    pattern masking, which is best-effort."""
    if "json" in content_type and complete:
        try:
            return _truncate(json.dumps(_mask_obj(json.loads(text)), ensure_ascii=False, separators=(",", ":")))
        except (ValueError, RecursionError):
            pass
    text = _JSON_SECRET_RE.sub(r'\1"' + _MASK + '"', text)
    text = _FORM_SECRET_RE.sub(r"\1" + _MASK, text)
    text = _truncate(text)
    # The buffer may already have cut the body at the limit, in which case
    # _truncate had nothing left to trim — still flag it as incomplete.
    if not complete and not text.endswith(_TRUNCATED_MARK):
        text += _TRUNCATED_MARK
    return text


_MAX_BODY_DEPTH = 20  # Cosmos rejects documents nested too deeply
_NO_LIMIT = 10**9
# Tried in order until the body fits LOG_BODY_MAX_BYTES: (longest text value, items per
# list, keys per object). The first step shortens nothing; it only enforces the depth cap.
_SHRINK_STEPS = ((_NO_LIMIT, _NO_LIMIT, _NO_LIMIT), (500, 50, 200), (200, 20, 100), (100, 10, 50), (50, 5, 25), (20, 3, 10))


def _shrink(value: Any, max_str: int, max_list: int, max_keys: int, depth: int = 0) -> Any:
    """Copy of a parsed JSON value with long text, long lists and big objects cut
    down (marked with ...[truncated] / ...[N more items]), so it is still valid JSON."""
    if depth >= _MAX_BODY_DEPTH:
        return "...[too deep]"
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + _TRUNCATED_MARK
    if isinstance(value, list):
        items = [_shrink(v, max_str, max_list, max_keys, depth + 1) for v in value[:max_list]]
        if len(value) > max_list:
            items.append(f"...[{len(value) - max_list} more items]")
        return items
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= max_keys:
                out["..."] = f"[{len(value) - max_keys} more keys]"
                break
            out[k] = _shrink(v, max_str, max_list, max_keys, depth + 1)
        return out
    return value


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _fit_json(parsed: Any) -> Any:
    for max_str, max_list, max_keys in _SHRINK_STEPS:
        candidate = _mask_obj(_shrink(parsed, max_str, max_list, max_keys))
        if _json_size(candidate) <= LOG_BODY_MAX_BYTES:
            return candidate
    # Still too big even with everything cut right down: keep just its outline.
    outline: Dict[str, Any] = {"truncated": True, "note": "too large to store; outline only"}
    if isinstance(parsed, dict):
        outline["keys"] = [str(k) for k in list(parsed)[:30]]
    else:
        outline["length"] = len(parsed)
    return outline


def _body_value(text: str, content_type: str, complete: bool) -> Any:
    """What to store for a request/response body. JSON is stored as real JSON, so
    the database shows a normal nested document instead of one long string full of
    backslashes: secrets are masked by key, and a body bigger than LOG_BODY_MAX_BYTES
    has its long values shortened until it fits. Only text that isn't a JSON
    object/array (form data, plain text, ...) is stored as redacted text."""
    if "json" in content_type:
        if not complete:  # bigger than LOG_BODY_PARSE_MAX_BYTES: not even read in full
            return {
                "truncated": True,
                "note": f"body larger than {LOG_BODY_PARSE_MAX_BYTES} bytes; not stored",
            }
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return _fit_json(parsed)
    return _redact_text(text, content_type, complete)


class _BodyBuffer:
    """Collects the first ``limit`` bytes of a body as it streams past."""

    def __init__(self, limit: int):
        self._limit = limit
        self._chunks: List[bytes] = []
        self._size = 0
        self.truncated = False

    def add(self, chunk: bytes) -> None:
        if not chunk:
            return
        room = self._limit - self._size
        if room <= 0:
            self.truncated = True
            return
        if len(chunk) > room:
            chunk = chunk[:room]
            self.truncated = True
        self._chunks.append(chunk)
        self._size += len(chunk)

    def text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", "replace")


def _is_textual(content_type: str) -> bool:
    return any(t in content_type for t in ("json", "text/", "x-www-form-urlencoded", "xml"))


def _header(headers, name: bytes) -> str:
    for key, value in headers or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return ""


# --- Record building -------------------------------------------------------------
def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def _failure_message(resp_text: str, complete: bool) -> Optional[str]:
    if complete:
        try:
            body = json.loads(resp_text)
        except (ValueError, RecursionError):
            body = None
        if isinstance(body, dict):
            msg = body.get("message") or body.get("detail")
            if msg:
                return _truncate(str(msg), 500)
    m = re.search(r'"(?:message|detail)"\s*:\s*"((?:[^"\\]|\\.)*)"', resp_text)
    return _truncate(m.group(1), 500) if m else None


def _build_record(
    *,
    ctx: Dict[str, Any],
    scope: dict,
    request_time: datetime,
    response_time: datetime,
    duration_ms: float,
    status_code: int,
    req_body: Optional[_BodyBuffer],
    resp_body: Optional[_BodyBuffer],
    req_content_type: str,
    resp_content_type: str,
    error: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    path = scope.get("path", "")
    sensitive = path in _SENSITIVE_PATHS

    if sensitive:
        raw_body = "[omitted: sensitive endpoint]"
        raw_response = "[omitted: sensitive endpoint]"
    else:
        if req_body is None:
            # Only reachable for a body we deliberately don't read (binary/multipart),
            # or no body at all (no content-type).
            raw_body = f"[omitted: content-type {req_content_type}]" if req_content_type else ""
        elif req_body._size == 0:
            raw_body = ""
        elif _is_textual(req_content_type):
            raw_body = _body_value(req_body.text(), req_content_type, not req_body.truncated)
        else:
            raw_body = f"[omitted: content-type {req_content_type or 'unknown'}]"

        if resp_body is None:
            raw_response = f"[omitted: content-type {resp_content_type}]" if resp_content_type else ""
        elif resp_body._size == 0:
            raw_response = ""
        else:
            raw_response = _body_value(resp_body.text(), resp_content_type, not resp_body.truncated)

    query = scope.get("query_string", b"").decode("latin-1")
    failure_msg: Optional[str] = None
    failed = status_code >= 400 or error is not None

    if not sensitive and resp_body is not None and resp_body._size:
        text = resp_body.text()
        complete = not resp_body.truncated
        # Many endpoints answer 200 with {"success": false, ...}; that is a failure too.
        if not failed and "json" in resp_content_type:
            soft_fail = False
            if complete:
                try:
                    parsed = json.loads(text)
                    soft_fail = isinstance(parsed, dict) and parsed.get("success") is False
                except (ValueError, RecursionError):
                    pass
            else:
                soft_fail = bool(_SUCCESS_FALSE_RE.search(text))
            failed = soft_fail
        if failed:
            failure_msg = _failure_message(text, complete)

    if error is not None and not failure_msg:
        failure_msg = error["message"]

    if failed and error is None and failure_msg:
        error = {"type": "ApiError", "message": failure_msg, "traceback": None}

    parts = list(ctx["notes"])
    if failed and failure_msg and failure_msg not in parts:
        parts.append(failure_msg)
    message = "; ".join(parts) if parts else ("OK" if not failed else f"HTTP {status_code}")

    return {
        # Same id as the IN_PROGRESS record written when the call arrived, so this
        # write replaces it (see _build_start_record).
        "id": ctx["log_id"],
        "request_id": ctx["request_id"],
        # When the call arrived (UTC, ISO 8601). Never changes when the record is
        # updated, unlike updated_at; same value as request_time.
        "timestamp": _iso(request_time),
        "request_time": _iso(request_time),
        "response_time": _iso(response_time),
        "duration_ms": duration_ms,
        "raw_request": {"query": _redact_text(query, "", True), "body": raw_body},
        "raw_response": raw_response,
        "status": "FAILURE" if failed else "SUCCESS",
        "status_code": status_code,
        "message": _truncate(message, 1000),
        "error_details": error,
        "user_id": ctx["user_id"],
        "user_role": ctx["user_role"],
        "api_endpoint": path,
        "http_method": scope.get("method", ""),
        "environment": ENVIRONMENT,
        "created_at": ctx["created_at"],  # when the call arrived (first write)
        "updated_at": _iso(datetime.now(timezone.utc)),  # when the response was recorded
    }


def _build_start_record(*, ctx: Dict[str, Any], scope: dict, request_time: datetime) -> Dict[str, Any]:
    """The record written the moment a call arrives, as IN_PROGRESS. Everything
    only known once the call has run (status code, user, bodies, duration...) is
    empty until _build_record replaces it with the finished record."""
    query = scope.get("query_string", b"").decode("latin-1")
    return {
        "id": ctx["log_id"],
        "request_id": ctx["request_id"],
        # When the call arrived (UTC, ISO 8601). Never changes when the record is
        # updated, unlike updated_at; same value as request_time.
        "timestamp": _iso(request_time),
        "request_time": _iso(request_time),
        "response_time": None,
        "duration_ms": None,
        "raw_request": {"query": _redact_text(query, "", True), "body": None},
        "raw_response": None,
        "status": "IN_PROGRESS",
        "status_code": None,
        "message": "Request received",
        "error_details": None,
        "user_id": None,
        "user_role": None,
        "api_endpoint": scope.get("path", ""),
        "http_method": scope.get("method", ""),
        "environment": ENVIRONMENT,
        "created_at": ctx["created_at"],
        "updated_at": ctx["created_at"],
    }


# --- Request ID sequence -----------------------------------------------------------
class RequestIdSequence:
    """Request IDs as an ever-increasing number (1, 2, 3, ...) that survives
    restarts and deployments and is unique across workers and instances.

    The counter lives in one Cosmos document (per ENVIRONMENT) in the api_logs
    container. Rather than updating it on every API call, each worker reserves a
    block of ``REQUEST_ID_BLOCK_SIZE`` numbers with one atomic server-side
    increment and hands them out from memory; the next block is fetched in the
    background before the current one runs out. Consequences, by design:
      * numbers are unique, never repeat, and never go back after a restart;
      * they rise within a worker but not strictly in time order across workers
        (worker A may hold 51-100 while worker B holds 101-150);
      * numbers left in a block when a worker stops are skipped (small gaps).
    If a block can't be reserved (Cosmos down, logging off), calls get a
    ``tmp-<hex>`` ID instead so requests never wait for or fail on it.
    """

    COUNTER_PARTITION = "counter"

    def __init__(self) -> None:
        self._container = None
        self._ranges: Deque[List[int]] = deque()  # [next, last] pairs still unused
        self._refill: Optional[asyncio.Task] = None
        self._retry_after = 0.0
        self._last_warning = 0.0

    @property
    def _remaining(self) -> int:
        return sum(r[1] - r[0] + 1 for r in self._ranges)

    async def start(self, container) -> None:
        self._container = container
        await self._reserve_block()

    async def stop(self) -> None:
        task, self._refill = self._refill, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._container = None
        self._ranges.clear()

    def next_id(self) -> str:
        """Next request ID. Synchronous and non-blocking; never raises."""
        try:
            while self._ranges and self._ranges[0][0] > self._ranges[0][1]:
                self._ranges.popleft()
            if self._remaining <= REQUEST_ID_BLOCK_SIZE // 2:
                self._schedule_refill()
            if self._ranges:
                rng = self._ranges[0]
                number = rng[0]
                rng[0] += 1
                return str(number)
        except Exception:
            logger.exception("Could not allocate a request ID")
        return f"tmp-{uuid.uuid4().hex[:12]}"

    def _schedule_refill(self) -> None:
        if self._container is None or (self._refill is not None and not self._refill.done()):
            return
        if time.monotonic() < self._retry_after:
            return
        try:
            self._refill = asyncio.get_running_loop().create_task(self._reserve_block())
        except RuntimeError:
            pass  # no running loop (not inside a request)

    async def _reserve_block(self) -> None:
        container = self._container
        if container is None:
            return
        try:
            from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError

            doc_id = f"request_id_counter:{ENVIRONMENT}"
            ops = [{"op": "incr", "path": "/value", "value": REQUEST_ID_BLOCK_SIZE}]
            try:
                item = await container.patch_item(item=doc_id, partition_key=self.COUNTER_PARTITION, patch_operations=ops)
            except CosmosResourceNotFoundError:
                try:
                    # ttl -1: never expires, even though the container expires log records.
                    await container.create_item(
                        body={"id": doc_id, "bucket": self.COUNTER_PARTITION, "value": 0, "ttl": -1}
                    )
                except CosmosResourceExistsError:
                    pass  # another worker created it first
                item = await container.patch_item(item=doc_id, partition_key=self.COUNTER_PARTITION, patch_operations=ops)
            last = int(item["value"])
            self._ranges.append([last - REQUEST_ID_BLOCK_SIZE + 1, last])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._retry_after = time.monotonic() + 5
            now = time.monotonic()
            if now - self._last_warning > 60:
                self._last_warning = now
                logger.warning("Could not reserve request ID numbers (%s); using tmp- IDs until it works", exc)


sequence = RequestIdSequence()


# --- Cosmos writer -----------------------------------------------------------------
class CosmosLogWriter:
    def __init__(self) -> None:
        self.enabled = False
        # A call is written twice: IN_PROGRESS when it arrives, then replaced by the
        # finished record (same id). Records waiting to be written are kept by id,
        # oldest first, so a newer version of a record replaces an older one that
        # hasn't been written yet (a fast call is then written only once).
        self._pending: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._inflight: Set[str] = set()  # ids being written right now
        # Newer version of a record whose older version is being written right now;
        # it waits so the older write can never land after (and overwrite) it.
        self._deferred: Dict[str, Dict[str, Any]] = {}
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._container = None
        self._last_warning = 0.0

    def emit(self, record: Dict[str, Any]) -> None:
        """Queue a record. Synchronous, non-blocking, never raises."""
        if not self.enabled:
            return
        try:
            # Partition key: <environment>:<yyyy-MM-dd-HH> from the request time (UTC).
            record["bucket"] = f"{record['environment']}:{record['request_time'][:13].replace('T', '-')}"
            rid = record["id"]
            if rid in self._inflight:
                self._deferred[rid] = record
            else:
                self._pending[rid] = record  # replaces an older version, keeping its place in line
                while len(self._pending) > _MAX_PENDING:
                    self._pending.popitem(last=False)  # database down: drop the oldest
            # Write right away (in the background) rather than waiting for the
            # next timer tick, so a call's record exists as soon as it arrives.
            if self._wake is not None:
                self._wake.set()
        except Exception:
            logger.exception("Could not queue API log record")

    async def start(self, database) -> None:
        if not API_LOG_ENABLED:
            logger.info("API call logging to Cosmos is turned off (API_LOG_ENABLED=false)")
            return
        try:
            from azure.cosmos import PartitionKey
            from azure.cosmos.exceptions import CosmosResourceExistsError

            options = dict(
                id=LOG_CONTAINER,
                partition_key=PartitionKey(path="/bucket"),
                indexing_policy=_INDEXING_POLICY,
                # Serverless account: no throughput is passed (it would be rejected).
                # TTL: -1 = on, no default expiry (documents then never expire).
                default_ttl=LOG_RETENTION_DAYS * 86400 if LOG_RETENTION_DAYS > 0 else -1,
            )
            try:
                self._container = await database.create_container_if_not_exists(**options)
            except CosmosResourceExistsError:
                # Another worker created it between our check and our create.
                self._container = database.get_container_client(LOG_CONTAINER)
        except Exception:
            # Logging must never stop the app from starting.
            logger.exception(
                "Could not set up the %r container; API call records will not be stored", LOG_CONTAINER
            )
            self._container = None
            return
        self.enabled = True
        self._sem = asyncio.Semaphore(_WRITE_CONCURRENCY)
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        # Sequential request IDs come from a counter in the same container.
        await sequence.start(self._container)
        logger.info("API call records are stored in Cosmos container %r (retention %s days)", LOG_CONTAINER, LOG_RETENTION_DAYS)

    async def stop(self) -> None:
        await sequence.stop()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self.enabled:
            try:
                await asyncio.wait_for(self._flush(), timeout=10)
            except Exception as exc:
                logger.warning("Could not flush API logs on shutdown (%d records lost): %s", len(self._pending), exc)
        self.enabled = False
        self._container = None  # the Cosmos client itself is closed by the app's lifespan

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=LOG_FLUSH_SECONDS)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self._flush()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error while flushing API logs")

    async def _upsert(self, record: Dict[str, Any]) -> None:
        async with self._sem:
            await self._container.upsert_item(body=record)

    def _release(self, batch: List[Dict[str, Any]], retry: List[Dict[str, Any]]) -> None:
        """A batch's writes are over: let waiting newer versions through, and put
        failed records back at the front of the queue."""
        retry_ids = {r["id"] for r in retry}
        for record in batch:
            rid = record["id"]
            self._inflight.discard(rid)
            newer = self._deferred.pop(rid, None)
            if newer is not None:
                self._pending[rid] = newer  # supersedes this version, whether or not it was written
            elif rid in retry_ids:
                self._pending[rid] = record
                self._pending.move_to_end(rid, last=False)

    async def _flush(self) -> None:
        while self._pending:
            batch = []
            for _ in range(min(_BATCH_RECORDS, len(self._pending))):
                rid, record = self._pending.popitem(last=False)
                self._inflight.add(rid)
                batch.append(record)
            try:
                results = await asyncio.gather(*(self._upsert(r) for r in batch), return_exceptions=True)
            except BaseException:
                # Cancelled mid-flush: put everything back. Re-writing a record
                # that already went through is harmless (upsert on the same id).
                self._release(batch, retry=batch)
                raise
            retry: List[Dict[str, Any]] = []
            first_error: Optional[BaseException] = None
            dropped = 0
            for record, result in zip(batch, results):
                if not isinstance(result, BaseException):
                    continue
                if isinstance(result, asyncio.CancelledError):
                    retry.append(record)
                    continue
                # A request the database rejects as invalid (400) or too large
                # (413) would fail forever: drop it instead of retrying.
                if getattr(result, "status_code", None) in (400, 413):
                    dropped += 1
                else:
                    retry.append(record)
                first_error = first_error or result
            self._release(batch, retry)
            if dropped:
                logger.warning("Dropped %d API log record(s) rejected by Cosmos: %s", dropped, first_error)
            if retry:
                now = time.monotonic()
                if now - self._last_warning > 60:
                    self._last_warning = now
                    logger.warning(
                        "Could not write API logs to Cosmos (%s); %d records waiting, will retry",
                        first_error,
                        len(self._pending),
                    )
                return


writer = CosmosLogWriter()


async def start_log_writer(database) -> None:
    await writer.start(database)


async def stop_log_writer() -> None:
    await writer.stop()


# --- ASGI middleware ---------------------------------------------------------------
class ApiLogMiddleware:
    """Pure ASGI middleware (not @app.middleware("http")) so the response body
    can be observed without buffering it or changing how it is streamed."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") == "OPTIONS" or scope.get("path") in _SKIP_PATHS:
            await self.app(scope, receive, send)
            return

        # Always assigned by the server (a client-sent X-Request-ID is ignored), so
        # IDs stay unique, sequential and can't be spoofed.
        request_id = sequence.next_id()
        request_time = datetime.now(timezone.utc)
        ctx: Dict[str, Any] = {
            "request_id": request_id,
            # The document id is the sequence number itself. Unique within an
            # environment (the counter never repeats a number), and the IN_PROGRESS
            # and finished writes share it, so the second replaces the first.
            "log_id": request_id,
            "created_at": _iso(request_time),
            "user_id": None,
            "user_role": None,
            "notes": [],
        }
        _request_ctx.set(ctx)

        capture = writer.enabled and scope.get("path") not in _SENSITIVE_PATHS
        req_content_type = _header(scope.get("headers"), b"content-type").lower()
        req_body = _BodyBuffer(LOG_BODY_PARSE_MAX_BYTES) if capture and _is_textual(req_content_type) else None
        resp_body: Optional[_BodyBuffer] = None
        resp_content_type = ""
        state: Dict[str, Any] = {"status": None, "response_time": None}

        started = time.perf_counter()

        # Written now, as IN_PROGRESS; replaced by the finished record when the
        # response is back. A call that never finishes (crash, hang) stays visible.
        try:
            writer.emit(_build_start_record(ctx=ctx, scope=scope, request_time=request_time))
        except Exception:
            logger.exception("Could not build the start record for an API call")

        async def receive_wrapper():
            message = await receive()
            if req_body is not None and message["type"] == "http.request":
                req_body.add(message.get("body", b""))
            return message

        async def send_wrapper(message):
            nonlocal resp_body, resp_content_type
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
                resp_content_type = _header(headers, b"content-type").lower()
                if capture and _is_textual(resp_content_type):
                    resp_body = _BodyBuffer(LOG_BODY_PARSE_MAX_BYTES)
            elif message["type"] == "http.response.body":
                if resp_body is not None:
                    resp_body.add(message.get("body", b""))
                if not message.get("more_body", False):
                    state["response_time"] = datetime.now(timezone.utc)
            await send(message)

        error: Optional[Dict[str, Any]] = None
        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except Exception as exc:
            # Unhandled error: the global handler in main.py turns it into the
            # 500 response (outside this middleware), so record it here.
            error = {
                "type": type(exc).__name__,
                "message": _truncate(str(exc), 1000),
                "traceback": _truncate(traceback.format_exc(), _TRACEBACK_MAX_CHARS),
            }
            if state["status"] is None:
                state["status"] = 500
            raise
        finally:
            try:
                response_time = state["response_time"] or datetime.now(timezone.utc)
                duration_ms = round((time.perf_counter() - started) * 1000, 2)
                status_code = state["status"] or 500
                record = _build_record(
                    ctx=ctx,
                    scope=scope,
                    request_time=request_time,
                    response_time=response_time,
                    duration_ms=duration_ms,
                    status_code=status_code,
                    req_body=req_body,
                    resp_body=resp_body,
                    req_content_type=req_content_type,
                    resp_content_type=resp_content_type,
                    error=error,
                )
                logger.info(
                    "%s %s -> %s %sms user=%s %s",
                    record["http_method"],
                    record["api_endpoint"],
                    record["status_code"],
                    record["duration_ms"],
                    record["user_id"] or "-",
                    record["status"],
                )
                writer.emit(record)
            except Exception:
                logger.exception("Could not build API log record")


# --- Logging format ------------------------------------------------------------------
class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id() or "-"
        return True


def install_request_id_logging(fmt: str) -> None:
    """Make every log line carry the current request ID (``%(request_id)s``)."""
    log_filter = _RequestIdFilter()
    formatter = logging.Formatter(fmt)
    for handler in logging.getLogger().handlers:
        handler.addFilter(log_filter)
        handler.setFormatter(formatter)
