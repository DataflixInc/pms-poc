import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Dict

from azure.cosmos import CosmosClient as SyncCosmosClient, PartitionKey
from azure.cosmos.aio import CosmosClient

from fastapi import FastAPI

from api_logger import start_log_writer, stop_log_writer

USERS_CONTAINER = "users"
SUBMISSIONS_CONTAINER = "submissions"
TEMPLATES_CONTAINER = "templates"
DRAFTS_CONTAINER = "drafts"


def get_sync_database():
    # For standalone scripts (inspect_cosmos.py etc.) that aren't part of the
    # running app's request lifecycle, so can't hook into lifespan() below —
    # a plain sync client/database handle, one place for the env-var reads
    # and connection setup instead of each script duplicating them.
    client = SyncCosmosClient(
        url=os.environ["COSMOS_ENDPOINT"],
        credential=os.environ["COSMOS_KEY"],
    )
    return client.get_database_client(os.environ["COSMOS_DATABASE"])


logger = logging.getLogger("pms")

# HR can now edit form questions at runtime (see the /api/hr/forms endpoints
# in main.py). The worker that handles an edit updates its own cache
# immediately; every other worker/instance picks the change up within this
# many seconds via refresh_templates_cache_if_stale below.
TEMPLATES_CACHE_MAX_AGE_SECONDS = 60


async def _load_templates_cache(database) -> Dict[int, dict]:
    # 4 rows, read on every request — loaded here rather than queried
    # per-request, so fetch_form_by_template_id-equivalent lookups are a dict
    # lookup, not a Cosmos round trip.
    container = database.get_container_client(TEMPLATES_CONTAINER)
    templates: Dict[int, dict] = {}
    async for item in container.read_all_items():
        templates[item["template_id"]] = item
    return templates


async def refresh_templates_cache_if_stale(app: FastAPI) -> None:
    if time.monotonic() - app.state.templates_loaded_at < TEMPLATES_CACHE_MAX_AGE_SECONDS:
        return
    # Stamped before the reload so concurrent requests don't all reload at once.
    app.state.templates_loaded_at = time.monotonic()
    try:
        app.state.templates_cache = await _load_templates_cache(app.state.database)
    except Exception:
        # Keep serving the previous cache; the next stale check retries.
        logger.exception("Failed to refresh the templates cache")


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = CosmosClient(
        url=os.environ["COSMOS_ENDPOINT"],
        credential=os.environ["COSMOS_KEY"],
    )

    database = client.get_database_client(os.environ["COSMOS_DATABASE"])

    app.state.cosmos_client = client
    app.state.database = database
    app.state.users_container = database.get_container_client(USERS_CONTAINER)
    app.state.templates_container = database.get_container_client(TEMPLATES_CONTAINER)
    app.state.submissions_container = database.get_container_client(SUBMISSIONS_CONTAINER)

    # Unlike the other containers above (provisioned ahead of time, just
    # referenced here), drafts is created on demand — it holds nothing but
    # disposable autosave data, so there's no migration/backup step that
    # needs to happen before it can exist. Same partition key as
    # submissions (/employee_email) since a draft is addressed exactly like
    # the submission it'll eventually become (see _resolve_target_employee
    # in main.py). Idempotent — safe to call on every startup.
    app.state.drafts_container = await database.create_container_if_not_exists(
        id=DRAFTS_CONTAINER, partition_key=PartitionKey(path="/employee_email")
    )

    # Load templates at startup
    app.state.templates_cache = await _load_templates_cache(database)
    app.state.templates_loaded_at = time.monotonic()

    # Stores one record per API call in the api_logs container (created on
    # first start, see api_logger.py). Never raises: logging must not stop
    # startup. Turn off with API_LOG_ENABLED=false.
    await start_log_writer(database)

    yield

    # Flush any queued API-call records before the process exits.
    await stop_log_writer()
    await client.close()