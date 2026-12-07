# fusion-audit-collector

OCI Function that collects audit logs from Oracle Fusion Cloud Applications via
`fndAuditRESTService` and publishes them to OCI Streaming.


## Architecture

```text
┌───────────────┐   POST    ┌─────────────────────┐
│  OCI Function │ ────────► │  Fusion Cloud       │
│  (Python 3.11)│ ◄──────── │  fndAuditRESTService│
└──────┬────────┘           └─────────────────────┘
       │
       ├──► OCI Streaming (audit events)
       ├──► OCI Object Storage (state + config)
       └──► OCI Vault (Fusion credentials)
```

## Prerequisites

### OCI Infrastructure

The following OCI resources must be created:

- **Functions Application** – `fn-<project>-<env>-fusionaudit`
- **OCI Streaming** – stream for audit events
- **Object Storage bucket** – for state (`last_run.json`) and configuration (`audit_config_<env>.json`)
- **OCI Vault secret** – Fusion credentials in JSON format
- **Dynamic Group + Policies** – granting the function access to Vault, Streaming, and Object Storage

### Deploy Tools

> **Note:** The install commands below use `brew` (macOS). Adapt to your platform's package manager.

| Tool          | Installation                                                              |
|---------------|---------------------------------------------------------------------------|
| OCI CLI       | `brew install oci-cli`                                                    |
| Fn CLI        | `brew install fn`                                                         |
| Docker        | Docker Desktop or Colima (`brew install colima && colima start`)          |
| docker-buildx | `brew install docker-buildx` (for cross-platform builds on Apple Silicon) |

## Configuration

### Function Application Config

The following environment variables are configured on the Functions Application:

| Variable                | Description                                                                   |
|-------------------------|-------------------------------------------------------------------------------|
| `FUSION_POD_URL`        | Fusion pod URL, e.g. `https://<your-pod>.fa.ocs.oraclecloud.com`              |
| `FUSION_AUDIT_ENDPOINT` | REST endpoint: `/fscmRestApi/fndAuditRESTService/audittrail/getaudithistory`  |
| `FUSION_PAGE_LIMIT`     | Max records per API call (default: `1000`)                                    |
| `VAULT_SECRET_OCID`     | OCID of the Vault secret containing Fusion credentials                        |
| `STREAM_OCID`           | OCID of the OCI Streaming stream                                              |
| `STREAM_BATCH_SIZE`     | Messages per batch to Streaming (default: `100`)                              |
| `STATE_BUCKET`          | Object Storage bucket for state and config                                    |
| `STATE_OBJECT`          | State file name (default: `last_run.json`)                                    |
| `AUDIT_CONFIG_OBJECT`   | Audit config file name (e.g. `audit_config_dev.json`)                         |
| `STATE_NAMESPACE`       | Object Storage namespace (auto-detected if empty)                             |

### State and Time Window

`getaudithistory` rejects time spans longer than 30 days. Each run therefore collects one window of at most
7 days, starting at `last_run` (the last 14 days on the first run), and stores the end of the window as the new
`last_run` – also when no data was found. If the function is behind, it catches up one window per run.
If every API call fails (e.g. auth or outage), or publishing to Streaming fails, the state is not updated and the
same window is retried on the next run.

The window is sent with a time of day (`fromDate`/`toDate` as `yyyy-MM-dd HH:mm:ss`, `timeZone: UTC`), so each
run only collects events since the previous run. Without `timeZone`, Fusion interprets the times in the pod's
default time zone, and ISO format (`2026-05-01T10:00:00Z`) is not parsed correctly. The window ends 5 minutes
before the invocation time, so audit rows written with a short delay are picked up by the next run.

When catching up (window longer than 2 hours), the function first fetches the timestamp of every row with a
lightweight call without attributes, and cuts the window at about 6000 rows. This prevents mass updates
(e.g. tens of thousands of rows during a migration, ~1–3 KB per row with attributes) from exceeding the
function's memory or timeout. Regular hourly runs (windows of slightly over 1 hour) skip this step.

### Paging and Message Size

In practice `getaudithistory` ignores `pageSize`/`pageNumber`: it returns all rows in a single response (also
more than 1000), and requesting the next page returns the same data. The function therefore stops paging when
the response has a different number of rows than `FUSION_PAGE_LIMIT`, when a page repeats the previous page,
or after 50 pages.

OCI Streaming allows at most 1 MiB per `PutMessages` request (and thus per message). Larger responses are split
into several messages, each with a part of `data.auditData`, and get the fields `part` and `parts`
(e.g. `1` of `4`). Small responses are sent as before, without these fields. Messages are sent in batches below
1 MiB, and the write rate is kept below ~1 MB/s (the per-partition limit). Rejected messages (e.g. throttling)
are logged with their error code and retried up to 5 times with increasing back-off.

### Backfill and Manual Windows

To collect older data, set `last_run` in `last_run.json` to the desired start time (UTC), e.g.
`{"last_run": "2026-05-01T00:00:00Z"}`. The function then catches up over several runs.

Alternatively, a specific window can be collected and published directly, without touching `last_run`, by
passing it in the request body (UTC, max 30 days). Use short windows for periods with mass updates so each
invocation stays within the 300 s timeout:

```bash
oci fn function invoke --function-id <FUNCTION_OCID> --file - --no-retry \
  --body '{"from": "2026-05-01 18:00:00", "to": "2026-05-01 18:30:00"}'
```

An empty body (as sent by the scheduler) or a non-JSON body runs the normal state-based collection.
Data that has already been sent is sent again, so the consumer should tolerate duplicates.

### Vault Secret Format

The OCI Vault secret must contain JSON. For OAuth (recommended):

```json
{"client_id": "...", "client_secret": "...", "token_url": "https://<your_idcs_url>/oauth2/v1/token", "scope": "urn:opc:resource:consumer::all"}
```

See [Configure 2-Legged OAuth Using Oracle IDCS/IAM](https://docs.oracle.com/en/cloud/saas/sales/faaps/Configure_OAuth_Using_Oracle_IDCS_or_IAM.html)
for setting up client credentials with Fusion.

### Audit Configuration (Object Storage)

The file `audit_config_<env>.json` in the state bucket defines which Fusion audit objects
to collect. Format:

```json
[
  {"product": "Ledger", "businessObjectType": "oracle.apps.financials.generalLedger.calendars.accounting.uiModel.view.PeriodStatusAuditVO"},
  {"product": "Receivables", "businessObjectType": "oracle.apps.financials.receivables.customerSetup.customerProfiles.model.view.CustomerProfileAuditVO"},
  {"product": "Procurement", "businessObjectType": "oracle.apps.prc.poz.suppliers.protectedModel.core.view.AuditSupplierVO"}
]
```

See `audit_config_dev.json` for a complete example with 50 VOs from an example/Dev environment.

Upload to Object Storage:

```bash
oci os object put \
  --bucket-name <STATE_BUCKET> \
  --file audit_config_dev.json \
  --name audit_config_dev.json \
  --profile <OCI_PROFILE>
```

## Fusion Cloud – Access

### Required Privileges

The user configured in the Vault secret requires the following privileges in Fusion Cloud:

| Privilege                        | Description                                                         |
|----------------------------------|---------------------------------------------------------------------|
| `FND_VIEW_AUDIT_HISTORY_PRIV`    | View Audit History                                                  |
| `FND_MANAGE_AUDIT_POLICIES_PRIV` | Manage Audit Policies (optional, for modifying audit policies)      |

Assign via **Security Console** in Fusion:
Navigator → Tools → Security Console → Users → find the user → assign role/privilege.

### Enabling Audit in Fusion

Audit must be enabled for the desired products/objects in Fusion:

Navigator → Setup and Maintenance → search **"Manage Audit Policies"** → Select products and objects → enable.

### Finding What Is Enabled (SQL)

Run these queries against the Fusion database (via OTBI, BI Publisher, or SQL Access):

**Count of enabled audit attributes:**

```sql
SELECT COUNT(DISTINCT VIEW_OBJECT) AS total_audit_objects
FROM FND_AUDIT_ATTRIBUTES
WHERE ENABLED_FLAG = 'Y' AND AUDIT_SWITCH = 'ON';
```

**List of all enabled View Objects:**

```sql
SELECT DISTINCT VIEW_OBJECT
FROM FND_AUDIT_ATTRIBUTES
WHERE ENABLED_FLAG = 'Y' AND AUDIT_SWITCH = 'ON'
ORDER BY VIEW_OBJECT;
```

**Find product name (WEBAPP) for each View Object:**

```sql
SELECT DISTINCT wam.WEBAPP AS product, a.VIEW_OBJECT AS businessObjectType
FROM FND_AUDIT_ATTRIBUTES a
JOIN FND_AUDIT_WEBAPP_AM wam
  ON LOWER(a.VIEW_OBJECT) LIKE '%' || LOWER(wam.WEBAPP) || '%'
WHERE a.ENABLED_FLAG = 'Y' AND a.AUDIT_SWITCH = 'ON'
ORDER BY 1, 2;
```

The output from this query maps directly to the entries in `audit_config_<env>.json` –
each row becomes a `{"product": "...", "businessObjectType": "..."}` entry.

**Note:** Some View Objects do not match a WEBAPP by package name. In practice the `product` field
in the API is not strictly validated – you can use a logical product name. Test with `test_audit_products.sh`.

For a more complete mapping, use `get_all_audit_vos.sql`. It matches View Objects to WEBAPP names by package
token, application module stem and module family, and marks the rest as `UNMAPPED` for manual mapping. It
returns `PRODUCT`, `BO_TYPE` and `MATCH_TYPE`; `BO_TYPE` is the `businessObjectType`, shortened because OTBI
limits column aliases to 15 characters. The query also runs as a BI Publisher data model.

### Audit Status Overview

```sql
SELECT DISTINCT ENABLED_FLAG, AUDIT_SWITCH, COUNT(*) AS cnt
FROM FND_AUDIT_ATTRIBUTES
GROUP BY ENABLED_FLAG, AUDIT_SWITCH;
```

## Fusion REST API

The function calls:

```http
POST /fscmRestApi/fndAuditRESTService/audittrail/getaudithistory
Content-Type: application/json

{
  "product": "Ledger",
  "businessObjectType": "oracle.apps.financials.generalLedger.calendars.accounting.uiModel.view.PeriodStatusAuditVO",
  "fromDate": "2026-05-19 09:00:00",
  "toDate": "2026-05-19 10:00:00",
  "timeZone": "UTC",
  "pageSize": "1000",
  "pageNumber": "1"
}
```

**Required parameters:** `product`, `businessObjectType`, `fromDate`, `toDate`

**Optional parameters:** `pageSize`, `pageNumber`, `eventType`, `user`, `timeZone`,
`includeAttributes`, `includeChildObjects`, `includeExtendedObjectIdentiferColumns`,
`includeImpersonator`, `attributeDetailMode`

`fromDate`/`toDate` accept `yyyy-MM-dd` or `yyyy-MM-dd HH:mm:ss`. A date-only `toDate` includes the whole day.
The span may not exceed 30 days ("Time Span is more than 30 days").

**Reference:** [Oracle Docs – fndAuditRESTService](https://docs.oracle.com/en/cloud/saas/applications-common/26b/farca/op-fscmrestapi-fndauditrestservice-audittrail-getaudithistory-post.html)

## Deploy

```bash
./deploy.sh d <OCI_PROFILE> [bump|no-bump]
```

Arguments:
- `d` – environment (`d`, `t`, `yt`, `p`)
- `<OCI_PROFILE>` – OCI CLI profile
- `bump` (default) / `no-bump` – whether `fn deploy` bumps the version in `func.yaml`. Use `no-bump` when deploying
  the same version to the next environment.

The script checks that Docker is available and starts Colima if it is installed and not running.

### Manual Test

```bash
fn invoke function fn-<project>-<env>-fusionaudit fusion-audit-collector
```

Or with the OCI CLI, optionally with an explicit window (see [Backfill and Manual Windows](#backfill-and-manual-windows)):

```bash
oci fn function invoke --function-id <FUNCTION_OCID> --file - --no-retry --read-timeout 330 --body ""
```

Use `--no-retry`: the OCI CLI otherwise retries failed invocations automatically, which starts the
same (possibly slow) collection several times.

## Testing the Audit Endpoint

Verify the API works directly:

```bash

curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"product":"Ledger","businessObjectType":"oracle.apps.financials.generalLedger.calendars.accounting.uiModel.view.PeriodStatusAuditVO","fromDate":"2026-05-01","toDate":"2026-05-19"}' \
  "https://<your-pod>.fa.ocs.oraclecloud.com/fscmRestApi/fndAuditRESTService/audittrail/getaudithistory"
```

Expected response: `{"actionName": "getAuditHistory", "status": "SUCCESS", ...}`

### Testing Unknown Product Names

Use `test_audit_products.sh` to test which product names work:

```bash
./test_audit_products.sh <client_id> <client_secret>
```

## Files

| File                     | Description                                             |
|--------------------------|---------------------------------------------------------|
| `func.py`                | Function logic                                          |
| `func.yaml`              | Fn definition (runtime, memory, timeout)                |
| `requirements.txt`       | Python dependencies                                     |
| `deploy.sh`              | Deploy script for OCI Functions                         |
| `audit_config_dev.json`  | Audit configuration for the dev environment (50 VOs)    |
| `test_audit_products.sh` | Helper script to test product/VO combinations           |
| `get_all_audit_vos.sql`  | Query that lists enabled audit VOs with product mapping |

## IAM: Dynamic Groups and Policies

The function runs with Resource Principal and requires two Dynamic Groups with
associated policies.

### Dynamic Group: fusion-audit-collectors-dg

Includes all functions in all active environment compartments:

```text
Any {{resource.type = 'fnfunc', resource.compartment.id = '<D_COMPARTMENT_OCID>'}, {resource.type = 'fnfunc', resource.compartment.id = '<T_COMPARTMENT_OCID>'}}
```

Policy (`fusion-audit-function-policy`):

```text
Allow dynamic-group fusion-audit-collectors-dg to read secret-bundles in compartment <env-compartment>
    where target.vault.id = '<VAULT_OCID>'
Allow dynamic-group fusion-audit-collectors-dg to read vaults in compartment <env-compartment>
    where target.vault.id = '<VAULT_OCID>'
Allow dynamic-group fusion-audit-collectors-dg to use keys in compartment <env-compartment>
    where target.key.id = '<KEY_OCID>'
Allow dynamic-group fusion-audit-collectors-dg to read streams in compartment <networking-compartment>
Allow dynamic-group fusion-audit-collectors-dg to manage objects in compartment <env-compartment>
    where target.bucket.name = '<STATE_BUCKET>'
Allow dynamic-group fusion-audit-collectors-dg to read objectstorage-namespaces in compartment <env-compartment>
```

The function also requires `stream-push` via policy
`allow-log-connector-to-write-stream`:

```text
Allow dynamic-group fusion-audit-collectors-dg to use stream-push in compartment <networking-compartment>
```

### Dynamic Group: resource-scheduler-fusionaudit-dg

For scheduling via OCI Resource Scheduler:

```text
All {resource.type = 'resourceschedule', resource.id = '<SCHEDULE_OCID>'}
```

Policy (`resource-scheduler-fusionaudit-policy`):

```text
Allow dynamic-group resource-scheduler-fusionaudit-dg to manage functions-family in compartment <env-compartment>
```


