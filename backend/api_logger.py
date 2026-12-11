"""Per-request API logging, archived to Azure Blob Storage.

Every API call produces one JSON record (see ``_build_record``) that is queued
in memory and appended in batches, by a background task, to an hourly JSON
Lines Append Blob:

    <LOG_CONTAINER>/logs/<ENVIRONMENT>/<yyyy>/<MM>/<dd>/<HH>-<instance>.jsonl

Design rules:
  * Logging must never slow down or break an API call. Capturing is cheap, the
    storage write happens off the request path, and any failure is swallowed
    (with a throttled warning on the normal ``pms`` logger).
  * Request/response bodies can contain personal data and tokens. They are
    redacted and size-capped before they leave the process, and the login
    endpoints' bodies are never stored (see ``_SENSITIVE_PATHS``).
  * Without storage configuration nothing is captured or uploaded; the
    middleware still assigns a request ID and writes one access-log line.
"""

import asyncio
import json
import logging
import os
import re
import time
import traceback
import uuid
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

logger = logging.getLogger("pms")

ENVIRONMENT = os.environ.get("ENVIRONMENT", "development").strip() or "development"
LOG_CONTAINER = os.environ.get("LOG_CONTAINER", "api-logs").strip() or "api-logs"
LOG_BODY_MAX_BYTES = int(os.environ.get("LOG_BODY_MAX_BYTES", "10240"))
LOG_FLUSH_SECONDS = float(os.environ.get("LOG_FLUSH_SECONDS", "5"))

_BATCH_RECORDS = 200  # flush early once this many records are waiting
_MAX_PENDING = 5000  # memory cap if storage is down; oldest records drop first
_MAX_BLOCK_BYTES = 3 * 1024 * 1024  # an append block is limited to 4 MiB
_TRACEBACK_MAX_CHARS = 8000

# Not worth logging (noise or no information).
_SKIP_PATHS = {"/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
# Bodies on these endpoints carry credentials (Microsoft ID token in, our JWT out).
_SENSITIVE_PATHS = {"/login/microsoft"}

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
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
        except ValueError:
            pass
    text = _JSON_SECRET_RE.sub(r'\1"' + _MASK + '"', text)
    text = _FORM_SECRET_RE.sub(r"\1" + _MASK, text)
    text = _truncate(text)
    # The buffer may already have cut the body at the limit, in which case
    # _truncate had nothing left to trim — still flag it as incomplete.
    if not complete and not text.endswith(_TRUNCATED_MARK):
        text += _TRUNCATED_MARK
    return text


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
        except ValueError:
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
            raw_body = _redact_text(req_body.text(), req_content_type, not req_body.truncated)
        else:
            raw_body = f"[omitted: content-type {req_content_type or 'unknown'}]"

        if resp_body is None:
            raw_response = f"[omitted: content-type {resp_content_type}]" if resp_content_type else ""
        elif resp_body._size == 0:
            raw_response = ""
        else:
            raw_response = _redact_text(resp_body.text(), resp_content_type, not resp_body.truncated)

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
                except ValueError:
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
        "id": str(uuid.uuid4()),
        "request_id": ctx["request_id"],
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
        "created_at": _iso(datetime.now(timezone.utc)),
    }


# --- Blob writer -----------------------------------------------------------------
class BlobLogWriter:
    def __init__(self) -> None:
        self.enabled = False
        self._pending: Deque[str] = deque(maxlen=_MAX_PENDING)
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._service = None
        self._credential = None
        self._container = None
        self._created: set = set()
        self._last_warning = 0.0
        # One blob per worker process: avoids workers contending on one append blob.
        instance = os.environ.get("WEBSITE_INSTANCE_ID", "local")[:8]
        self._instance = f"{re.sub(r'[^A-Za-z0-9]', '', instance) or 'local'}-{os.getpid()}"

    def emit(self, record: Dict[str, Any]) -> None:
        """Queue a record. Synchronous, non-blocking, never raises."""
        if not self.enabled:
            return
        try:
            self._pending.append(json.dumps(record, ensure_ascii=False, default=str, separators=(",", ":")))
            if len(self._pending) >= _BATCH_RECORDS and self._wake is not None:
                self._wake.set()
        except Exception:
            logger.exception("Could not queue API log record")

    async def start(self) -> None:
        conn = os.environ.get("LOG_STORAGE_CONNECTION_STRING", "").strip()
        account_url = os.environ.get("LOG_STORAGE_ACCOUNT_URL", "").strip()
        if not conn and not account_url:
            logger.info("API log storage is not configured; API call records will not be archived")
            return
        try:
            from azure.core.exceptions import ResourceExistsError
            from azure.storage.blob.aio import BlobServiceClient

            if conn:
                self._service = BlobServiceClient.from_connection_string(conn)
            else:
                from azure.identity.aio import DefaultAzureCredential

                self._credential = DefaultAzureCredential()
                self._service = BlobServiceClient(account_url=account_url, credential=self._credential)
            self._container = self._service.get_container_client(LOG_CONTAINER)
            try:
                await self._container.create_container()
            except ResourceExistsError:
                pass
            except Exception as exc:
                # e.g. the identity may not be allowed to create containers; the
                # container may already exist, so carry on and let writes decide.
                logger.warning("Could not create log container %r: %s", LOG_CONTAINER, exc)
        except Exception:
            logger.exception("API log storage could not be initialised; API call records will not be archived")
            await self._close_clients()
            return
        self.enabled = True
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("API call records are archived to blob container %r", LOG_CONTAINER)

    async def stop(self) -> None:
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
        await self._close_clients()

    async def _close_clients(self) -> None:
        for client in (self._service, self._credential):
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
        self._service = None
        self._credential = None
        self._container = None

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

    async def _flush(self) -> None:
        while self._pending:
            batch: List[str] = []
            size = 0
            while self._pending and size < _MAX_BLOCK_BYTES:
                line = self._pending.popleft()
                batch.append(line)
                size += len(line.encode("utf-8")) + 1
            data = ("\n".join(batch) + "\n").encode("utf-8")
            try:
                await self._append(data)
            except BaseException as exc:
                self._pending.extendleft(reversed(batch))  # keep for the next attempt
                if not isinstance(exc, Exception):
                    raise
                now = time.monotonic()
                if now - self._last_warning > 60:
                    self._last_warning = now
                    logger.warning(
                        "Could not write API logs to blob storage (%s); %d records waiting, will retry",
                        exc,
                        len(self._pending),
                    )
                return

    async def _append(self, data: bytes) -> None:
        from azure.core import MatchConditions
        from azure.core.exceptions import HttpResponseError

        now = datetime.now(timezone.utc)
        env = re.sub(r"[^A-Za-z0-9_-]", "_", ENVIRONMENT)
        name = f"logs/{env}/{now:%Y/%m/%d}/{now:%H}-{self._instance}.jsonl"
        blob = self._container.get_blob_client(name)
        if name not in self._created:
            try:
                await blob.create_append_blob(match_condition=MatchConditions.IfMissing)
            except HttpResponseError as exc:
                if exc.status_code not in (409, 412):  # already exists is fine
                    raise
            self._created = {n for n in self._created if n.startswith(f"logs/{env}/{now:%Y/%m/%d}/")}
            self._created.add(name)
        await blob.append_block(data)


writer = BlobLogWriter()


async def start_log_writer() -> None:
    await writer.start()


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

        incoming = _header(scope.get("headers"), b"x-request-id")
        request_id = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex
        ctx: Dict[str, Any] = {"request_id": request_id, "user_id": None, "user_role": None, "notes": []}
        _request_ctx.set(ctx)

        capture = writer.enabled and scope.get("path") not in _SENSITIVE_PATHS
        req_content_type = _header(scope.get("headers"), b"content-type").lower()
        req_body = _BodyBuffer(LOG_BODY_MAX_BYTES) if capture and _is_textual(req_content_type) else None
        resp_body: Optional[_BodyBuffer] = None
        resp_content_type = ""
        state: Dict[str, Any] = {"status": None, "response_time": None}

        request_time = datetime.now(timezone.utc)
        started = time.perf_counter()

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
                    resp_body = _BodyBuffer(LOG_BODY_MAX_BYTES)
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
