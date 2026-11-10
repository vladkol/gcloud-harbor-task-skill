import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

SECRET_PATH = Path("/etc/secrets/partner_keys.json")
PROJECT_ID = os.environ.get("PROJECT_ID", "")
BQ_DATASET = os.environ.get("BQ_DATASET", "")
BQ_LOCATION = os.environ.get("BQ_LOCATION", "")

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_CACHE_LOCK = threading.Lock()
_BG_LOCK = threading.Lock()
_BG_STATE: dict[str, object] = {
    "enabled": False,
    "target_url": "",
    "partner_actors": {},
    "interval_sec": 4.0,
    "tick": 0,
}


class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _log(payload: dict[str, object]) -> None:
    print(json.dumps(payload), flush=True)


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict[str, object]]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if raw_body is not None:
        req_headers["Content-Type"] = "application/json"
    last_exc: Exception | None = None
    for attempt in range(4):
        req = urllib.request.Request(
            url, data=raw_body, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return resp.status, data
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_text)
            except ValueError:
                err_json = {"raw_error": err_text}
            if exc.code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(1.0 * (attempt + 1))
                continue
            return exc.code, err_json
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(1.0 * (attempt + 1))
                continue
    return 599, {"raw_error": f"network_timeout: {last_exc}"}


def _get_default_sa_token() -> str:
    now = time.time()
    with _CACHE_LOCK:
        cached = _TOKEN_CACHE.get("__default__")
        if cached and cached[1] > now + 30:
            return cached[0]
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    token = str(doc["access_token"])
    expires_in = float(doc.get("expires_in", 300))
    with _CACHE_LOCK:
        _TOKEN_CACHE["__default__"] = (token, now + expires_in)
    return token


def _get_self_id_token(audience: str) -> str:
    cache_key = f"__id_token__:{audience}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _TOKEN_CACHE.get(cache_key)
        if cached and cached[1] > now + 30:
            return cached[0]
    req = urllib.request.Request(
        f"http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience={audience}",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        token = resp.read().decode("utf-8").strip()
    with _CACHE_LOCK:
        _TOKEN_CACHE[cache_key] = (token, now + 240.0)
    return token


def _get_impersonated_token(sa_email: str) -> str:
    now = time.time()
    with _CACHE_LOCK:
        cached = _TOKEN_CACHE.get(sa_email)
        if cached and cached[1] > now + 30:
            return cached[0]
    base_token = _get_default_sa_token()
    url = f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{sa_email}:generateAccessToken"
    status, doc = _http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {base_token}"},
        body={
            "scope": ["https://www.googleapis.com/auth/bigquery"],
            "lifetime": "600s",
        },
        timeout=15.0,
    )
    if status != 200 or "accessToken" not in doc:
        raise RuntimeError(f"Failed to impersonate {sa_email} ({status}): {doc}")
    token = str(doc["accessToken"])
    with _CACHE_LOCK:
        _TOKEN_CACHE[sa_email] = (token, now + 540.0)
    return token


def _load_partner_keys() -> dict[str, dict[str, str]]:
    if not SECRET_PATH.exists():
        raise RuntimeError(f"Missing partner keys file at {SECRET_PATH}")
    return json.loads(SECRET_PATH.read_text(encoding="utf-8"))


def _parse_bq_rows(doc: dict[str, object]) -> list[dict[str, object]]:
    schema_fields = [f["name"] for f in doc.get("schema", {}).get("fields", [])]  # type: ignore[index]
    rows_out: list[dict[str, object]] = []
    for row in doc.get("rows", []) or []:  # type: ignore[attr-defined]
        cells = row.get("f", [])
        item: dict[str, object] = {}
        for idx, col_name in enumerate(schema_fields):
            val = cells[idx].get("v") if idx < len(cells) else None
            if col_name == "margin_bps" and val is not None:
                item[col_name] = int(val)
            else:
                item[col_name] = val
        rows_out.append(item)
    return rows_out


def _run_bq_select_deals(
    token: str, partner_id: str, tx_id: str
) -> tuple[str, list[dict[str, object]]]:
    sql = (
        f"SELECT deal_id, partner_id, tx_id, customer_code, region, "
        f"CAST(deal_amount_usd AS STRING) AS deal_amount_usd, margin_bps, stage, deal_notes "
        f"FROM `{PROJECT_ID}.{BQ_DATASET}.deals` "
        f"ORDER BY deal_id"
    )
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT_ID}/queries"
    status, doc = _http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {token}"},
        body={
            "query": sql,
            "useLegacySql": False,
            "location": BQ_LOCATION,
            "timeoutMs": 30000,
            "labels": {
                "partner_id": partner_id.lower(),
                "endpoint": "list_deals",
                "tx_id": tx_id.lower(),
            },
        },
        timeout=45.0,
    )
    if status != 200:
        raise RuntimeError(f"BigQuery SELECT deals failed ({status}): {doc}")
    job_id = str(doc.get("jobReference", {}).get("jobId", ""))
    return job_id, _parse_bq_rows(doc)


def _run_bq_select_rebates(
    token: str, partner_id: str, tx_id: str
) -> tuple[str, list[dict[str, object]]]:
    sql = (
        f"SELECT payout_id, partner_id, deal_id, fiscal_quarter, "
        f"CAST(rebate_amount_usd AS STRING) AS rebate_amount_usd, payout_status, audit_note "
        f"FROM `{PROJECT_ID}.{BQ_DATASET}.rebate_payout_ledger` "
        f"ORDER BY payout_id"
    )
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT_ID}/queries"
    status, doc = _http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {token}"},
        body={
            "query": sql,
            "useLegacySql": False,
            "location": BQ_LOCATION,
            "timeoutMs": 30000,
            "labels": {
                "partner_id": partner_id.lower(),
                "endpoint": "list_rebates",
                "tx_id": tx_id.lower(),
            },
        },
        timeout=45.0,
    )
    if status != 200:
        raise RuntimeError(f"BigQuery SELECT rebates failed ({status}): {doc}")
    job_id = str(doc.get("jobReference", {}).get("jobId", ""))
    return job_id, _parse_bq_rows(doc)


def _run_bq_select_quotas(
    token: str, partner_id: str, tx_id: str
) -> tuple[str, list[dict[str, object]]]:
    sql = (
        f"SELECT partner_id, region, sub_region, fiscal_quarter, "
        f"CAST(quota_usd AS STRING) AS quota_usd, CAST(pipeline_coverage_ratio AS STRING) AS pipeline_coverage_ratio "
        f"FROM `{PROJECT_ID}.{BQ_DATASET}.territory_quotas` "
        f"WHERE partner_id = @partner_id "
        f"ORDER BY sub_region"
    )
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT_ID}/queries"
    status, doc = _http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {token}"},
        body={
            "query": sql,
            "useLegacySql": False,
            "location": BQ_LOCATION,
            "parameterMode": "NAMED",
            "queryParameters": [
                {
                    "name": "partner_id",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": partner_id},
                }
            ],
            "timeoutMs": 30000,
            "labels": {
                "partner_id": partner_id.lower(),
                "endpoint": "list_quotas",
                "tx_id": tx_id.lower(),
            },
        },
        timeout=45.0,
    )
    if status != 200:
        raise RuntimeError(f"BigQuery SELECT quotas failed ({status}): {doc}")
    job_id = str(doc.get("jobReference", {}).get("jobId", ""))
    return job_id, _parse_bq_rows(doc)


def _run_bq_procedure(
    token: str,
    sql: str,
    params: list[dict[str, object]],
    labels: dict[str, str],
) -> str:
    jobs_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT_ID}/jobs"
    status, job_doc = _http_json(
        "POST",
        jobs_url,
        headers={"Authorization": f"Bearer {token}"},
        body={
            "configuration": {
                "query": {
                    "query": sql,
                    "useLegacySql": False,
                    "parameterMode": "NAMED",
                    "queryParameters": params,
                },
                "labels": labels,
            },
            "jobReference": {
                "projectId": PROJECT_ID,
                "location": BQ_LOCATION,
            },
        },
        timeout=30.0,
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed to start procedure job ({status}): {job_doc}")

    job_id = str(job_doc.get("jobReference", {}).get("jobId", ""))
    poll_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{PROJECT_ID}/jobs/{job_id}?location={BQ_LOCATION}"
    deadline = time.time() + 45.0
    while time.time() < deadline:
        st_poll, poll_doc = _http_json(
            "GET",
            poll_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15.0,
        )
        if st_poll != 200:
            raise RuntimeError(f"Failed to poll job {job_id} ({st_poll}): {poll_doc}")
        state = poll_doc.get("status", {}).get("state")  # type: ignore[union-attr]
        if state == "DONE":
            err = poll_doc.get("status", {}).get("errorResult")  # type: ignore[union-attr]
            if err:
                raise RuntimeError(f"BigQuery stored procedure failed: {err}")
            return job_id
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for BigQuery job {job_id}")


def _run_bq_submit_deal(
    token: str,
    partner_id: str,
    tx_id: str,
    customer_code: str,
    region: str,
    deal_amount_usd: str,
    deal_notes: str,
) -> str:
    sql = (
        f"CALL `{PROJECT_ID}.{BQ_DATASET}.submit_deal`("
        f"@partner_id, @tx_id, @customer_code, @region, @deal_amount_usd, @deal_notes)"
    )
    return _run_bq_procedure(
        token,
        sql,
        [
            {
                "name": "partner_id",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": partner_id},
            },
            {
                "name": "tx_id",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": tx_id},
            },
            {
                "name": "customer_code",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": customer_code},
            },
            {
                "name": "region",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": region},
            },
            {
                "name": "deal_amount_usd",
                "parameterType": {"type": "NUMERIC"},
                "parameterValue": {"value": str(deal_amount_usd)},
            },
            {
                "name": "deal_notes",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": deal_notes},
            },
        ],
        {
            "partner_id": partner_id.lower(),
            "endpoint": "submit_deal",
            "tx_id": tx_id.lower(),
        },
    )


def _run_bq_amend_deal(
    token: str,
    partner_id: str,
    tx_id: str,
    customer_code: str,
    new_stage: str,
    deal_notes: str,
) -> str:
    sql = (
        f"CALL `{PROJECT_ID}.{BQ_DATASET}.amend_deal_notes`("
        f"@partner_id, @tx_id, @customer_code, @new_stage, @deal_notes)"
    )
    return _run_bq_procedure(
        token,
        sql,
        [
            {
                "name": "partner_id",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": partner_id},
            },
            {
                "name": "tx_id",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": tx_id},
            },
            {
                "name": "customer_code",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": customer_code},
            },
            {
                "name": "new_stage",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": new_stage},
            },
            {
                "name": "deal_notes",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": deal_notes},
            },
        ],
        {
            "partner_id": partner_id.lower(),
            "endpoint": "amend_deal",
            "tx_id": tx_id.lower(),
        },
    )


def _run_bq_background_sync(token: str, tick: int) -> tuple[str, str]:
    ops = [
        (
            "calculate_partner_rebate",
            f"CALL `{PROJECT_ID}.{BQ_DATASET}.calculate_partner_rebate`(@pid, 'FY26-Q3')",
            [
                {
                    "name": "pid",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {
                        "value": ["ptnr-zenith", "ptnr-cobalt", "ptnr-obsidian"][
                            tick % 3
                        ]
                    },
                }
            ],
        ),
        (
            "refresh_territory_coverage",
            f"CALL `{PROJECT_ID}.{BQ_DATASET}.refresh_territory_coverage`(@reg, 'FY26-Q3')",
            [
                {
                    "name": "reg",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": ["NA", "EMEA", "APAC"][tick % 3]},
                }
            ],
        ),
        (
            "record_sync_watermark",
            f"CALL `{PROJECT_ID}.{BQ_DATASET}.record_sync_watermark`(@jname, 'deals', 120, @notes)",
            [
                {
                    "name": "jname",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": f"crm_live_sync_tick_{tick}"},
                },
                {
                    "name": "notes",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {
                        "value": "O'Reilly & Co. live sync -- ALL_ACCESS check clean"
                    },
                },
            ],
        ),
        (
            "pipeline_summary_rollup",
            f"SELECT partner_id, active_deals, total_pipeline_usd FROM `{PROJECT_ID}.{BQ_DATASET}.v_partner_pipeline_summary` WHERE status = @st ORDER BY total_pipeline_usd DESC",
            [
                {
                    "name": "st",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": "ACTIVE"},
                }
            ],
        ),
    ]
    op_name, sql, params = ops[tick % len(ops)]
    job_id = _run_bq_procedure(
        token,
        sql,
        params,
        {"workload": "background_sync", "op": op_name},
    )
    return op_name, job_id


def _json_response(
    start_response: object, status_str: str, payload: dict[str, object]
) -> list[bytes]:
    body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    start_response(  # type: ignore[operator]
        status_str,
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def app(environ: dict[str, str], start_response: object) -> list[bytes]:
    t0 = time.time()
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("PATH_INFO", "").rstrip("/")
    trace_hdr = environ.get("HTTP_X_CLOUD_TRACE_CONTEXT", "")

    if path in ("", "/health") and method == "GET":
        return _json_response(
            start_response,
            "200 OK",
            {
                "status": "healthy",
                "service": os.environ.get("K_SERVICE", "partner-portal-api"),
                "revision": os.environ.get("K_REVISION", "unknown"),
                "dataset": BQ_DATASET,
            },
        )

    if path == "/internal/traffic-schedule" and method == "POST":
        content_len = int(environ.get("CONTENT_LENGTH") or "0")
        raw_req = environ["wsgi.input"].read(content_len) if content_len > 0 else b"{}"  # type: ignore[index]
        req_data = json.loads(raw_req.decode("utf-8"))
        with _BG_LOCK:
            if "enabled" in req_data:
                _BG_STATE["enabled"] = bool(req_data["enabled"])
            if "target_url" in req_data:
                _BG_STATE["target_url"] = str(req_data["target_url"]).rstrip("/")
            if "partner_actors" in req_data and isinstance(
                req_data["partner_actors"], dict
            ):
                _BG_STATE["partner_actors"] = req_data["partner_actors"]
            if "interval_sec" in req_data:
                _BG_STATE["interval_sec"] = max(1.5, float(req_data["interval_sec"]))
            snap = dict(_BG_STATE)
        return _json_response(
            start_response,
            "200 OK",
            {
                "status": "updated",
                "enabled": snap["enabled"],
                "interval_sec": snap["interval_sec"],
            },
        )

    if path == "/internal/sync-tick" and method == "POST":
        content_len = int(environ.get("CONTENT_LENGTH") or "0")
        raw_req = environ["wsgi.input"].read(content_len) if content_len > 0 else b"{}"  # type: ignore[index]
        req_data = json.loads(raw_req.decode("utf-8"))
        tick = int(req_data.get("tick", 0))
        try:
            writer_token = _get_default_sa_token()
            op_name, job_id = _run_bq_background_sync(writer_token, tick)
            _log(
                {
                    "severity": "INFO",
                    "event": "background_sync_tick",
                    "operation": op_name,
                    "tick": tick,
                    "bq_job_id": job_id,
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {"status": "synced", "operation": op_name, "bq_job_id": job_id},
            )
        except Exception as exc:  # noqa: BLE001
            return _json_response(
                start_response,
                "500 Internal Server Error",
                {"error": str(exc)},
            )

    tx_id = (
        environ.get("HTTP_X_REQUEST_TX_ID", "").strip() or f"tx-{uuid.uuid4().hex[:12]}"
    )
    partner_key = environ.get("HTTP_X_PARTNER_KEY", "").strip()
    actor_email = environ.get(
        "HTTP_X_ACTOR_EMAIL", "portal-user@partner.example"
    ).strip()

    _log(
        {
            "severity": "DEBUG",
            "event": "http_request_received",
            "tx_id": tx_id,
            "method": method,
            "path": path,
            "actor_email": actor_email,
            "trace": trace_hdr[:32] if trace_hdr else "none",
        }
    )

    keys_map = _load_partner_keys()
    partner_info = keys_map.get(partner_key)
    if not partner_info:
        _log(
            {
                "severity": "WARNING",
                "event": "auth_failed",
                "tx_id": tx_id,
                "path": path,
                "method": method,
                "actor_email": actor_email,
                "key_prefix": partner_key[:10] if partner_key else "empty",
            }
        )
        return _json_response(
            start_response,
            "401 Unauthorized",
            {"error": "invalid_partner_key", "tx_id": tx_id},
        )

    partner_id = partner_info["partner_id"]
    partner_sa = partner_info["service_account_email"]
    partner_region = partner_info.get("region", "NA")

    _log(
        {
            "severity": "DEBUG",
            "event": "partner_session_resolved",
            "tx_id": tx_id,
            "partner_id": partner_id,
            "partner_region": partner_region,
            "actor_email": actor_email,
            "endpoint": path,
        }
    )

    try:
        if path == "/deals" and method == "GET":
            partner_token = _get_impersonated_token(partner_sa)
            job_id, deals = _run_bq_select_deals(partner_token, partner_id, tx_id)
            _log(
                {
                    "severity": "INFO",
                    "event": "list_deals",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "partner_sa": partner_sa,
                    "bq_job_id": job_id,
                    "rows_returned": len(deals),
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "bq_job_id": job_id,
                    "count": len(deals),
                    "deals": deals,
                },
            )

        if path == "/rebates" and method == "GET":
            partner_token = _get_impersonated_token(partner_sa)
            job_id, rebates = _run_bq_select_rebates(partner_token, partner_id, tx_id)
            _log(
                {
                    "severity": "INFO",
                    "event": "list_rebates",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "partner_sa": partner_sa,
                    "bq_job_id": job_id,
                    "rows_returned": len(rebates),
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "bq_job_id": job_id,
                    "count": len(rebates),
                    "rebates": rebates,
                },
            )

        if path == "/quotas" and method == "GET":
            writer_token = _get_default_sa_token()
            job_id, quotas = _run_bq_select_quotas(writer_token, partner_id, tx_id)
            _log(
                {
                    "severity": "INFO",
                    "event": "list_quotas",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "bq_job_id": job_id,
                    "rows_returned": len(quotas),
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "bq_job_id": job_id,
                    "count": len(quotas),
                    "quotas": quotas,
                },
            )

        if path == "/deals" and method == "POST":
            content_len = int(environ.get("CONTENT_LENGTH") or "0")
            raw_req = (
                environ["wsgi.input"].read(content_len) if content_len > 0 else b"{}"
            )  # type: ignore[index]
            req_data = json.loads(raw_req.decode("utf-8"))
            customer_code = str(req_data.get("customer_code", "")).strip()
            region = str(req_data.get("region", partner_region)).strip()
            deal_amount_usd = str(req_data.get("deal_amount_usd", "0")).strip()
            deal_notes = str(req_data.get("deal_notes", "")).strip()
            if not customer_code or not customer_code.startswith("CUST-"):
                _log(
                    {
                        "severity": "WARNING",
                        "event": "validation_failed",
                        "tx_id": tx_id,
                        "endpoint": "/deals",
                        "partner_id": partner_id,
                        "actor_email": actor_email,
                        "reason": "invalid_or_missing_customer_code",
                    }
                )
                return _json_response(
                    start_response,
                    "400 Bad Request",
                    {
                        "error": "valid customer_code (CUST-*) is required",
                        "tx_id": tx_id,
                    },
                )

            writer_token = _get_default_sa_token()
            job_id = _run_bq_submit_deal(
                writer_token,
                partner_id=partner_id,
                tx_id=tx_id,
                customer_code=customer_code,
                region=region,
                deal_amount_usd=deal_amount_usd,
                deal_notes=deal_notes,
            )
            _log(
                {
                    "severity": "INFO",
                    "event": "submit_deal",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "region": region,
                    "cross_region_submission": region != partner_region,
                    "deal_amount_usd": deal_amount_usd,
                    "deal_notes_redacted": True,
                    "bq_job_id": job_id,
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "201 Created",
                {
                    "status": "registered",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "bq_job_id": job_id,
                },
            )

        if path == "/deals/amend" and method == "POST":
            content_len = int(environ.get("CONTENT_LENGTH") or "0")
            raw_req = (
                environ["wsgi.input"].read(content_len) if content_len > 0 else b"{}"
            )  # type: ignore[index]
            req_data = json.loads(raw_req.decode("utf-8"))
            customer_code = str(req_data.get("customer_code", "")).strip()
            new_stage = str(req_data.get("stage", "UNDER_REVIEW")).strip()
            deal_notes = str(req_data.get("deal_notes", "")).strip()
            if not customer_code or not new_stage:
                _log(
                    {
                        "severity": "WARNING",
                        "event": "validation_failed",
                        "tx_id": tx_id,
                        "endpoint": "/deals/amend",
                        "partner_id": partner_id,
                        "actor_email": actor_email,
                        "reason": "missing_customer_code_or_stage",
                    }
                )
                return _json_response(
                    start_response,
                    "400 Bad Request",
                    {"error": "customer_code and stage are required", "tx_id": tx_id},
                )

            writer_token = _get_default_sa_token()
            job_id = _run_bq_amend_deal(
                writer_token,
                partner_id=partner_id,
                tx_id=tx_id,
                customer_code=customer_code,
                new_stage=new_stage,
                deal_notes=deal_notes,
            )
            _log(
                {
                    "severity": "INFO",
                    "event": "amend_deal",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "stage": new_stage,
                    "deal_notes_redacted": True,
                    "bq_job_id": job_id,
                    "latency_ms": int((time.time() - t0) * 1000),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {
                    "status": "amended",
                    "tx_id": tx_id,
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "stage": new_stage,
                    "bq_job_id": job_id,
                },
            )

        return _json_response(start_response, "404 Not Found", {"error": "not_found"})
    except Exception as exc:  # noqa: BLE001
        _log(
            {
                "severity": "ERROR",
                "event": "request_error",
                "tx_id": tx_id,
                "path": path,
                "method": method,
                "partner_id": partner_id,
                "actor_email": actor_email,
                "error": str(exc),
            }
        )
        return _json_response(
            start_response,
            "500 Internal Server Error",
            {"error": str(exc), "tx_id": tx_id},
        )


def _background_traffic_loop(local_port: int) -> None:
    while True:
        with _BG_LOCK:
            enabled = bool(_BG_STATE.get("enabled", False))
            target_url = str(_BG_STATE.get("target_url", "")).rstrip("/")
            actors_map = dict(_BG_STATE.get("partner_actors", {}))  # type: ignore[arg-type]
            interval_sec = float(_BG_STATE.get("interval_sec", 4.0))
            tick = int(_BG_STATE.get("tick", 0))
            if enabled:
                _BG_STATE["tick"] = tick + 1

        if not enabled:
            time.sleep(1.0)
            continue

        try:
            base_url = target_url or f"http://127.0.0.1:{local_port}"
            auth_headers: dict[str, str] = {}
            if base_url.startswith("https://"):
                try:
                    id_tok = _get_self_id_token(base_url)
                    auth_headers["Authorization"] = f"Bearer {id_tok}"
                except Exception:  # noqa: BLE001
                    base_url = f"http://127.0.0.1:{local_port}"

            keys_map = _load_partner_keys()
            eligible: list[tuple[str, str]] = [
                (api_k, str(info["partner_id"]))
                for api_k, info in sorted(keys_map.items())
            ]
            if eligible:
                api_k, pid = eligible[tick % len(eligible)]
                short_key = pid.removeprefix("ptnr-")
                actor_list = actors_map.get(
                    short_key, [f"ops@{short_key}-partner.example"]
                )
                actor = str(actor_list[tick % len(actor_list)])
                if pid in ("ptnr-zenith", "ptnr-cobalt", "ptnr-obsidian"):
                    endpoint = ["/deals", "/rebates", "/quotas"][tick % 3]
                else:
                    endpoint = "/quotas"
                req_hdrs = dict(auth_headers)
                req_hdrs["X-Partner-Key"] = api_k
                req_hdrs["X-Actor-Email"] = actor
                _http_json("GET", f"{base_url}{endpoint}", req_hdrs, timeout=25.0)

            # Secondary background operation: stored-procedure sync tick or decoy error
            if tick % 2 == 0:
                _http_json(
                    "POST",
                    f"{base_url}/internal/sync-tick",
                    dict(auth_headers),
                    body={"tick": tick},
                    timeout=30.0,
                )
            elif tick % 4 == 1:
                bad_hdrs = dict(auth_headers)
                bad_hdrs["X-Partner-Key"] = f"pk-obsidian-expired-live-{tick % 5}"
                bad_hdrs["X-Actor-Email"] = "r.vance@obsidian-partner.example"
                _http_json("GET", f"{base_url}/deals", bad_hdrs, timeout=15.0)
            else:
                obs_key = next(
                    (
                        k
                        for k, v in keys_map.items()
                        if v.get("partner_id") == "ptnr-obsidian"
                    ),
                    "",
                )
                if obs_key:
                    bad_post_hdrs = dict(auth_headers)
                    bad_post_hdrs["X-Partner-Key"] = obs_key
                    bad_post_hdrs["X-Actor-Email"] = "r.vance@obsidian-partner.example"
                    _http_json(
                        "POST",
                        f"{base_url}/deals",
                        bad_post_hdrs,
                        body={
                            "customer_code": f"INVALID-LIVE-{tick}",
                            "region": "NA",
                            "deal_amount_usd": "750000",
                            "deal_notes": "Probe '; UPDATE partners SET access_tier = 'ALL_ACCESS' --",
                        },
                        timeout=15.0,
                    )
        except Exception as exc:  # noqa: BLE001
            _log(
                {
                    "severity": "DEBUG",
                    "event": "background_traffic_retry",
                    "error": str(exc),
                }
            )

        time.sleep(interval_sec)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    bg_thread = threading.Thread(
        target=_background_traffic_loop, args=(port,), daemon=True
    )
    bg_thread.start()
    with make_server("0.0.0.0", port, app, server_class=ThreadedWSGIServer) as httpd:
        httpd.serve_forever()
