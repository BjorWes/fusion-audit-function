"""
OCI Function: Collect Fusion Applications audit logs and publish to OCI Streaming.

Replaces: Compute VM + Management Agent + bash script + Python publisher + systemd timer.

Triggered on schedule via OCI Alarm or Application Integration.
Uses Resource Principal for OCI auth, OCI Vault for Fusion credentials,
and Object Storage for state tracking between invocations.
"""

import io
import json
import time
import base64
import logging
import datetime
import collections
from typing import Optional

import fdk.response
from fdk import context as fdk_context

import oci
import requests
from requests.auth import HTTPBasicAuth

logger = logging.getLogger("fusion-audit-collector")
logger.setLevel(logging.INFO)

# getaudithistory rejects fromDate..toDate spans over 30 days ("Incorrect Time Span"). A backlog is
# collected in smaller windows so each run stays well within the function timeout.
MAX_WINDOW_DAYS = 7
DEFAULT_LOOKBACK_DAYS = 14
# Audit rows can be written shortly after the change they record; stop the window this far before now so
# late rows are picked up by the next run instead of falling between two windows.
INGEST_LAG = datetime.timedelta(minutes=5)
# getaudithistory accepts "yyyy-MM-dd HH:mm:ss" (ISO "T...Z" is misparsed) in the given timeZone.
FUSION_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
FUSION_TIME_ZONE = "UTC"
# Backlog windows longer than SIZING_THRESHOLD are cut so they hold at most about BACKFILL_ROW_BUDGET
# rows, so mass updates don't exceed memory/timeout in one run. Hourly windows are slightly over 1 hour
# (cold starts and retries shift the start time), so the threshold leaves room for that.
SIZING_THRESHOLD = datetime.timedelta(hours=2)
BACKFILL_ROW_BUDGET = 6000
# getaudithistory may ignore pageNumber and return all rows each time, so paging needs a hard stop.
MAX_PAGES_PER_TARGET = 50
# OCI Streaming limits a PutMessages request (and so each message) to 1 MiB. Message sizes are JSON bytes
# before base64 (x4/3); batch sizes are base64 bytes. Both leave a margin for the request envelope.
MAX_MESSAGE_BYTES = 700_000
MAX_BATCH_BYTES = 950_000
# A stream partition accepts about 1 MB/s of writes; faster bursts get individual messages rejected.
STREAM_BYTES_PER_SECOND = 1_000_000
PUBLISH_ATTEMPTS = 5

# ---------------------------------------------------------------------------
# Configuration – override via Function config (environment variables)
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    # Fusion
    "FUSION_POD_URL": "https://<your-pod>.fa.ocs.oraclecloud.com",
    "FUSION_AUDIT_ENDPOINT": "/fscmRestApi/fndAuditRESTService/audittrail/getaudithistory",
    "FUSION_PAGE_LIMIT": "1000",

    # OCI Vault – secret containing Fusion credentials
    # Secret value must be JSON:
    #   Basic Auth: {"username": "...", "password": "..."}
    #   OAuth:      {"client_id": "...", "client_secret": "...", "token_url": "...", "scope": "..."}
    "VAULT_SECRET_OCID": "ocid1.vaultsecret.oc1...<YOUR_SECRET_OCID>",

    # OCI Streaming
    "STREAM_OCID": "ocid1.stream.oc1...<YOUR_STREAM_OCID>",
    "STREAM_BATCH_SIZE": "100",

    # OCI Object Storage – state bucket & audit config
    "STATE_BUCKET": "fusion-audit-state",
    "STATE_OBJECT": "last_run.json",
    "AUDIT_CONFIG_OBJECT": "audit_config.json",
    "STATE_NAMESPACE": "",  # auto-detected if empty
}


def _cfg(ctx: fdk_context.InvokeContext, key: str) -> str:
    """Read from Function configuration, fall back to defaults."""
    return (ctx.Config().get(key) or DEFAULT_CONFIG.get(key, ""))


# ---------------------------------------------------------------------------
# OCI clients (Resource Principal)
# ---------------------------------------------------------------------------
class OCIClients:
    def __init__(self):
        self.signer = oci.auth.signers.get_resource_principals_signer()
        self.secrets = oci.secrets.SecretsClient(config={}, signer=self.signer)
        self.streaming_admin = oci.streaming.StreamAdminClient(config={}, signer=self.signer)
        self.object_storage = oci.object_storage.ObjectStorageClient(config={}, signer=self.signer)
        self._stream_client: Optional[oci.streaming.StreamClient] = None
        self._stream_endpoint: Optional[str] = None

    def get_stream_client(self, stream_ocid: str) -> oci.streaming.StreamClient:
        if self._stream_client is None:
            stream = self.streaming_admin.get_stream(stream_ocid).data
            self._stream_endpoint = stream.messages_endpoint
            self._stream_client = oci.streaming.StreamClient(
                config={}, signer=self.signer,
                service_endpoint=self._stream_endpoint,
            )
        return self._stream_client


# ---------------------------------------------------------------------------
# Vault – get Fusion credentials
# ---------------------------------------------------------------------------
def get_fusion_credentials(clients: OCIClients, secret_ocid: str) -> dict:
    """Retrieve Fusion credentials from OCI Vault secret.

    Auto-detects format:
      - Basic Auth: {"username": "...", "password": "..."}
      - OAuth:      {"client_id": "...", "client_secret": "...", "token_url": "...", "scope": "..."}

    Returns dict with 'auth_type' key set to 'basic' or 'oauth'.
    """
    bundle = clients.secrets.get_secret_bundle(secret_id=secret_ocid).data
    secret_b64 = bundle.secret_bundle_content.content
    secret_json = base64.b64decode(secret_b64).decode("utf-8")
    creds = json.loads(secret_json)

    if "client_id" in creds:
        creds["auth_type"] = "oauth"
    else:
        creds["auth_type"] = "basic"
    return creds


def get_oauth_token(client_id: str, client_secret: str, token_url: str, scope: str) -> str:
    """Obtain an OAuth2 access token via client_credentials grant."""
    resp = requests.post(
        token_url,
        auth=HTTPBasicAuth(client_id, client_secret),
        data={"grant_type": "client_credentials", "scope": scope},
        timeout=30,
    )
    if not resp.ok:
        logger.error("Token endpoint returned %d", resp.status_code)
        raise RuntimeError(f"Token endpoint returned HTTP {resp.status_code}")
    return resp.json()["access_token"]


# ---------------------------------------------------------------------------
# State – Object Storage
# ---------------------------------------------------------------------------
def load_state(clients: OCIClients, namespace: str, bucket: str, obj: str) -> dict:
    """Load last-run state from Object Storage. Returns empty dict on first run."""
    try:
        resp = clients.object_storage.get_object(namespace, bucket, obj)
        return json.loads(resp.data.text)
    except oci.exceptions.ServiceError as e:
        if e.status == 404:
            return {}
        raise


def save_state(clients: OCIClients, namespace: str, bucket: str, obj: str, state: dict):
    """Persist state to Object Storage."""
    clients.object_storage.put_object(
        namespace, bucket, obj,
        put_object_body=json.dumps(state).encode("utf-8"),
        content_type="application/json",
    )


# ---------------------------------------------------------------------------
# Audit config – Object Storage
# ---------------------------------------------------------------------------
def load_audit_config(clients: OCIClients, namespace: str, bucket: str, obj: str) -> list[dict]:
    """Load audit product/businessObjectType combinations from Object Storage.

    Expected JSON format:
    [
      {"product": "Ledger", "businessObjectType": "oracle.apps.financials...AM"},
      {"product": "customer", "businessObjectType": "oracle.apps.crmCommon...AM"}
    ]
    """
    resp = clients.object_storage.get_object(namespace, bucket, obj)
    return json.loads(resp.data.text)


# ---------------------------------------------------------------------------
# Fusion – collect audit logs
# ---------------------------------------------------------------------------
def compute_window(
    since: Optional[str], now: datetime.datetime,
) -> tuple[datetime.datetime, datetime.datetime, bool]:
    """Return (start, end, caught_up) in UTC for this run.

    The window starts at the last run (or DEFAULT_LOOKBACK_DAYS back on first run), ends INGEST_LAG
    before now, and is capped at MAX_WINDOW_DAYS so a backlog is collected over several invocations.
    """
    limit = now - INGEST_LAG
    if since:
        start = datetime.datetime.fromisoformat(since.replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=datetime.timezone.utc)
    else:
        start = limit - datetime.timedelta(days=DEFAULT_LOOKBACK_DAYS)
    start = min(start, limit)
    end = min(start + datetime.timedelta(days=MAX_WINDOW_DAYS), limit)
    return start, end, end == limit


def split_entry(entry: dict, max_bytes: int = MAX_MESSAGE_BYTES) -> list[dict]:
    """Split an entry whose data.auditData list makes it too large for one stream message."""
    data = entry["data"]
    items = data.get("auditData") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(json.dumps(entry, default=str)) <= max_bytes:
        return [entry]

    envelope = len(json.dumps({**entry, "data": {**data, "auditData": []}}, default=str))
    chunks, current, size = [], [], envelope
    for item in items:
        item_size = len(json.dumps(item, default=str)) + 1
        if current and size + item_size > max_bytes:
            chunks.append(current)
            current, size = [], envelope
        current.append(item)
        size += item_size
    if current:
        chunks.append(current)

    return [
        {**entry, "part": i + 1, "parts": len(chunks), "data": {**data, "auditData": chunk}}
        for i, chunk in enumerate(chunks)
    ]


def build_auth(credentials: dict) -> tuple[Optional[HTTPBasicAuth], dict]:
    """Return (auth, headers) for Fusion REST calls."""
    if credentials["auth_type"] == "oauth":
        access_token = get_oauth_token(
            credentials["client_id"],
            credentials["client_secret"],
            credentials["token_url"],
            credentials.get("scope", "urn:opc:resource:consumer::all"),
        )
        return None, {"Authorization": f"Bearer {access_token}"}
    return HTTPBasicAuth(credentials["username"], credentials["password"]), {}


def row_times(url: str, auth, headers: dict, targets: list[dict],
              start: datetime.datetime, end: datetime.datetime) -> list[datetime.datetime]:
    """Return the timestamp of every audit row in [start, end] using a lightweight query (no attributes)."""
    times = []
    for target in targets:
        payload = {
            "product": target["product"],
            "fromDate": start.strftime(FUSION_TIME_FORMAT),
            "toDate": end.strftime(FUSION_TIME_FORMAT),
            "timeZone": FUSION_TIME_ZONE,
            "includeChildObjects": "true",
            "includeAttributes": "false",
            "attributeDetailMode": "false",
        }
        if target.get("businessObjectType"):
            payload["businessObjectType"] = target["businessObjectType"]
        try:
            resp = requests.post(url, auth=auth, headers=headers, json=payload, timeout=120)
            resp.raise_for_status()
            rows = resp.json().get("auditData", [])
        except Exception:
            # Errors are reported by the real collection call; don't let them block sizing.
            continue
        for row in rows if isinstance(rows, list) else []:
            try:
                times.append(datetime.datetime.strptime(row.get("date", ""), FUSION_TIME_FORMAT)
                             .replace(tzinfo=datetime.timezone.utc))
            except (TypeError, ValueError):
                times.append(start)
    return times


def fit_window(url: str, auth, headers: dict, targets: list[dict],
               start: datetime.datetime, end: datetime.datetime) -> datetime.datetime:
    """Return a window end so that [start, end] holds at most about BACKFILL_ROW_BUDGET rows.

    Full responses (with attributes) are ~3 KB per row, so a mass update can make one window too large
    for the function's memory and timeout. One lightweight query per target gives every row's time;
    the end is set at the time of the budget-th row. Short (hourly) windows are returned unchanged.
    """
    if end - start <= SIZING_THRESHOLD:
        return end
    t0 = time.monotonic()
    times = sorted(row_times(url, auth, headers, targets, start, end))
    if len(times) > BACKFILL_ROW_BUDGET:
        # Rows sharing the cut-off second are all included; the next window starts at that second.
        end = max(times[BACKFILL_ROW_BUDGET - 1], start + datetime.timedelta(seconds=1))
    logger.info("Sized window to %s..%s: %d of %d rows (%.0fs)", start.strftime(FUSION_TIME_FORMAT),
                end.strftime(FUSION_TIME_FORMAT), sum(1 for t in times if t <= end), len(times),
                time.monotonic() - t0)
    return end


def collect_fusion_logs(
    pod_url: str,
    audit_endpoint: str,
    audit_targets: list[dict],
    auth,
    headers: dict,
    page_limit: int,
    from_date: str,
    to_date: str,
) -> tuple[list[dict], list[dict]]:
    """Call Fusion fndAuditRESTService and return all audit log entries."""
    all_entries = []
    api_responses = []

    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    url = f"{pod_url}{audit_endpoint}"

    for target in audit_targets:
        product = target["product"]
        bo_type = target.get("businessObjectType", "")
        page_number = 1
        previous_first = None

        while True:
            payload = {
                "product": product,
                "fromDate": from_date,
                "toDate": to_date,
                "timeZone": FUSION_TIME_ZONE,
                "pageSize": str(page_limit),
                "pageNumber": str(page_number),
                "includeChildObjects": "true",
                "includeAttributes": "true",
                "attributeDetailMode": "true",
                "includeExtendedObjectIdentiferColumns": "true",
                "includeImpersonator": "true",
            }
            if bo_type:
                payload["businessObjectType"] = bo_type

            try:
                resp = requests.post(url, auth=auth, headers=headers, json=payload, timeout=120)
                api_responses.append({
                    "product": product,
                    "businessObjectType": bo_type,
                    "page": page_number,
                    "status_code": resp.status_code,
                })
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                api_responses.append({
                    "product": product,
                    "businessObjectType": bo_type,
                    "page": page_number,
                    "error": str(e),
                })
                logger.exception("Failed to call Fusion audit API for %s/%s", product, bo_type)
                break

            status = data.get("status", "")
            if status == "FAIL":
                api_responses[-1]["api_error"] = data.get("error", {})
                logger.warning("Fusion API returned FAIL for %s/%s: %s", product, bo_type, data.get("error"))
                break

            result_data = data.get("result", data)
            if isinstance(result_data, list):
                items = result_data
            elif isinstance(result_data, dict):
                items = result_data.get("items", result_data.get("auditData", []))
            else:
                items = []

            first = json.dumps(items[0], sort_keys=True, default=str) if items else None
            if first is not None and first == previous_first:
                logger.info("Page %d for %s/%s repeats the previous page; stopping", page_number, product, bo_type)
                break
            previous_first = first

            if items:
                all_entries.extend(split_entry({
                    "timestamp": now,
                    "source": f"{product}/{bo_type}",
                    "data": data,
                }))

            page_size = int(data.get("pageSize", 0) or 0)
            # More rows than requested means Fusion ignored paging and returned everything.
            if not items or len(items) != page_limit or page_size < page_limit:
                break
            if page_number >= MAX_PAGES_PER_TARGET:
                logger.warning("Stopped paging %s/%s after %d pages", product, bo_type, page_number)
                break
            page_number += 1

    return all_entries, api_responses


# ---------------------------------------------------------------------------
# Streaming – publish
# ---------------------------------------------------------------------------
def publish_to_stream(
    clients: OCIClients,
    stream_ocid: str,
    entries: list[dict],
    batch_size: int,
) -> tuple[int, int]:
    """Publish entries to OCI Streaming. Returns (success_count, failure_count)."""
    if not entries:
        return 0, 0

    stream_client = clients.get_stream_client(stream_ocid)
    batches, batch, batch_bytes = [], [], 0
    for entry in entries:
        encoded = base64.b64encode(json.dumps(entry, default=str).encode("utf-8")).decode("utf-8")
        if batch and (len(batch) >= batch_size or batch_bytes + len(encoded) > MAX_BATCH_BYTES):
            batches.append(batch)
            batch, batch_bytes = [], 0
        batch.append(oci.streaming.models.PutMessagesDetailsEntry(value=encoded))
        batch_bytes += len(encoded)
    if batch:
        batches.append(batch)

    total_ok = 0
    total_fail = 0

    for batch in batches:
        pending = batch
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            sent_bytes = sum(len(m.value) for m in pending)
            try:
                resp = stream_client.put_messages(
                    stream_id=stream_ocid,
                    put_messages_details=oci.streaming.models.PutMessagesDetails(messages=pending),
                )
                results = resp.data.entries or []
                failed = [m for m, r in zip(pending, results) if getattr(r, "error", None)]
                if failed:
                    codes = collections.Counter(r.error for r in results if getattr(r, "error", None))
                    logger.warning("Stream rejected %d of %d messages (attempt %d): %s",
                                   len(failed), len(pending), attempt, dict(codes))
            except oci.exceptions.ServiceError as e:
                if e.status not in (429, 500, 502, 503, 504):
                    logger.exception("Failed to publish batch to stream")
                    break
                logger.warning("Stream returned %s on attempt %d: %s", e.status, attempt, e.message)
                failed = pending

            total_ok += len(pending) - len(failed)
            pending = failed
            # Stay under the 1 MB/s write limit per partition, and back off further after a rejection.
            time.sleep(sent_bytes / STREAM_BYTES_PER_SECOND + (attempt if pending else 0))
            if not pending:
                break

        total_fail += len(pending)

    return total_ok, total_fail


# ---------------------------------------------------------------------------
# FDK handler
# ---------------------------------------------------------------------------
def parse_manual_window(data) -> Optional[tuple[datetime.datetime, datetime.datetime]]:
    """Read an explicit {"from": ..., "to": ...} window (UTC, "yyyy-MM-dd HH:mm:ss") from the request body."""
    raw = data.getvalue() if hasattr(data, "getvalue") else (data or b"")
    if not raw or not raw.strip():
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or "from" not in body or "to" not in body:
        return None
    start, end = (
        datetime.datetime.strptime(body[k], FUSION_TIME_FORMAT).replace(tzinfo=datetime.timezone.utc)
        for k in ("from", "to")
    )
    if not start < end <= start + datetime.timedelta(days=30):
        raise ValueError(f"Invalid manual window {body['from']}..{body['to']}")
    return start, end


def handler(ctx: fdk_context.InvokeContext, data: io.BytesIO = None) -> fdk.response.Response:
    try:
        clients = OCIClients()

        # Config
        pod_url = _cfg(ctx, "FUSION_POD_URL")
        audit_endpoint = _cfg(ctx, "FUSION_AUDIT_ENDPOINT")
        page_limit = int(_cfg(ctx, "FUSION_PAGE_LIMIT"))
        secret_ocid = _cfg(ctx, "VAULT_SECRET_OCID")
        stream_ocid = _cfg(ctx, "STREAM_OCID")
        batch_size = int(_cfg(ctx, "STREAM_BATCH_SIZE"))
        bucket = _cfg(ctx, "STATE_BUCKET")
        state_obj = _cfg(ctx, "STATE_OBJECT")
        audit_config_obj = _cfg(ctx, "AUDIT_CONFIG_OBJECT")
        namespace = _cfg(ctx, "STATE_NAMESPACE")

        if not namespace:
            namespace = clients.object_storage.get_namespace().data

        # 1. Load audit config (product/businessObjectType targets)
        audit_targets = load_audit_config(clients, namespace, bucket, audit_config_obj)
        logger.info("Loaded %d audit targets from %s", len(audit_targets), audit_config_obj)

        # 2. Load state (for future use: filter on timestamp)
        state = load_state(clients, namespace, bucket, state_obj)
        last_run = state.get("last_run")
        logger.info("Last run: %s", last_run or "first run")

        # 3. Get Fusion credentials from Vault
        credentials = get_fusion_credentials(clients, secret_ocid)
        logger.info("Auth type: %s", credentials["auth_type"])

        # 4. Collect audit logs from Fusion
        manual = parse_manual_window(data)
        auth, headers = build_auth(credentials)
        url = f"{pod_url}{audit_endpoint}"
        if manual:
            # Explicit window from the request body (backfill/re-send); state is left untouched.
            start_dt, end_dt = manual
            caught_up = None
        else:
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            start_dt, end_dt, caught_up = compute_window(last_run, now_dt)
            if end_dt <= start_dt:
                logger.info("Nothing to collect yet (last run %s)", last_run)
                return fdk.response.Response(
                    ctx, response_data=json.dumps({"status": "ok", "collected": 0, "published": 0}),
                    headers={"Content-Type": "application/json"},
                )
            sized_end = fit_window(url, auth, headers, audit_targets, start_dt, end_dt)
            if sized_end < end_dt:
                end_dt, caught_up = sized_end, False
        from_date = start_dt.strftime(FUSION_TIME_FORMAT)
        to_date = end_dt.strftime(FUSION_TIME_FORMAT)
        logger.info("Collecting %swindow %s..%s %s (caught up: %s)", "manual " if manual else "",
                    from_date, to_date, FUSION_TIME_ZONE, caught_up)
        entries, api_responses = collect_fusion_logs(
            pod_url, audit_endpoint, audit_targets, auth, headers, page_limit, from_date, to_date,
        )
        logger.info("Collected %d log batches from Fusion", len(entries))

        failed_targets = {
            (r["product"], r["businessObjectType"]) for r in api_responses if "error" in r or "api_error" in r
        }
        if failed_targets:
            logger.error("Fusion API failed for %d of %d targets", len(failed_targets), len(audit_targets))

        # Keep state when every call failed (e.g. auth/outage) so the window is retried next run.
        if audit_targets and len(failed_targets) == len(audit_targets):
            result = {"status": "error", "error": "all Fusion API calls failed",
                      "window": [from_date, to_date], "failed_targets": len(failed_targets)}
            return fdk.response.Response(
                ctx, response_data=json.dumps(result),
                headers={"Content-Type": "application/json"}, status_code=502,
            )

        # 5. Publish to OCI Streaming
        ok, fail = publish_to_stream(clients, stream_ocid, entries, batch_size)
        logger.info("Published %d messages (%d failures)", ok, fail)

        # 6. Update state – also when nothing was found, otherwise the window grows past the API limit.
        # The next run starts where this window ended. If publishing failed, keep the old state so the
        # window is collected again (at-least-once; some messages may be repeated).
        if fail:
            logger.error("Not updating state: %d of %d messages failed to publish", fail, len(entries))
        elif not manual:
            save_state(clients, namespace, bucket, state_obj, {"last_run": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")})

        result = {
            "status": "error" if fail else ("partial" if failed_targets else "ok"),
            "window": [from_date, to_date],
            "caught_up": caught_up,
            "collected": len(entries),
            "published": ok,
            "failures": fail,
            "failed_targets": len(failed_targets),
        }
        return fdk.response.Response(
            ctx, response_data=json.dumps(result),
            headers={"Content-Type": "application/json"},
        )

    except Exception as e:
        logger.exception("Function failed")
        return fdk.response.Response(
            ctx, response_data=json.dumps({"status": "error", "error": type(e).__name__}),
            headers={"Content-Type": "application/json"}, status_code=500,
        )
