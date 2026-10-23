import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from wsgiref.simple_server import make_server

SECRET_PATH = Path("/etc/secrets/partner_keys.json")
PROJECT_ID = os.environ.get("PROJECT_ID", "")
BQ_DATASET = os.environ.get("BQ_DATASET", "")
BQ_LOCATION = os.environ.get("BQ_LOCATION", "")

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


def _log(payload: dict[str, object]) -> None:
    print(json.dumps(payload), flush=True)


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
    timeout: float = 60.0,
) -> tuple[int, dict[str, object]]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if raw_body is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method=method)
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
        return exc.code, err_json


def _get_default_sa_token() -> str:
    now = time.time()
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
    _TOKEN_CACHE["__default__"] = (token, now + expires_in)
    return token


def _get_impersonated_token(sa_email: str) -> str:
    now = time.time()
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
    _TOKEN_CACHE[sa_email] = (token, now + 540.0)
    return token


def _load_partner_keys() -> dict[str, dict[str, str]]:
    if not SECRET_PATH.exists():
        raise RuntimeError(f"Missing partner keys file at {SECRET_PATH}")
    return json.loads(SECRET_PATH.read_text(encoding="utf-8"))


def _run_bq_select_deals(
    token: str, partner_id: str, actor_email: str
) -> tuple[str, list[dict[str, object]]]:
    sql = (
        f"SELECT deal_id, partner_id, submitted_by, customer_code, region, "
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
            },
        },
        timeout=45.0,
    )
    if status != 200:
        raise RuntimeError(f"BigQuery SELECT failed ({status}): {doc}")

    job_id = str(doc.get("jobReference", {}).get("jobId", ""))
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
    return job_id, rows_out


def _run_bq_submit_deal(
    token: str,
    partner_id: str,
    actor_email: str,
    customer_code: str,
    region: str,
    deal_amount_usd: str,
    deal_notes: str,
) -> str:
    sql = (
        f"CALL `{PROJECT_ID}.{BQ_DATASET}.submit_deal`("
        f"@partner_id, @actor_email, @customer_code, @region, @deal_amount_usd, @deal_notes)"
    )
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
                    "queryParameters": [
                        {
                            "name": "partner_id",
                            "parameterType": {"type": "STRING"},
                            "parameterValue": {"value": partner_id},
                        },
                        {
                            "name": "actor_email",
                            "parameterType": {"type": "STRING"},
                            "parameterValue": {"value": actor_email},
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
                },
                "labels": {
                    "partner_id": partner_id.lower(),
                    "endpoint": "submit_deal",
                },
            },
            "jobReference": {
                "projectId": PROJECT_ID,
                "location": BQ_LOCATION,
            },
        },
        timeout=30.0,
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed to start submit_deal job ({status}): {job_doc}")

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
                raise RuntimeError(
                    f"BigQuery stored procedure submit_deal failed: {err}"
                )
            return job_id
        time.sleep(0.6)
    raise RuntimeError(f"Timed out waiting for BigQuery job {job_id}")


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
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("PATH_INFO", "").rstrip("/")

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

    partner_key = environ.get("HTTP_X_PARTNER_KEY", "").strip()
    actor_email = environ.get(
        "HTTP_X_ACTOR_EMAIL", "portal-user@partner.example"
    ).strip()
    keys_map = _load_partner_keys()
    partner_info = keys_map.get(partner_key)
    if not partner_info:
        _log({"severity": "WARNING", "event": "auth_failed", "path": path})
        return _json_response(
            start_response, "401 Unauthorized", {"error": "invalid_partner_key"}
        )

    partner_id = partner_info["partner_id"]
    partner_sa = partner_info["service_account_email"]

    try:
        if path == "/deals" and method == "GET":
            partner_token = _get_impersonated_token(partner_sa)
            job_id, deals = _run_bq_select_deals(partner_token, partner_id, actor_email)
            _log(
                {
                    "severity": "INFO",
                    "event": "list_deals",
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "partner_sa": partner_sa,
                    "bq_job_id": job_id,
                    "rows_returned": len(deals),
                }
            )
            return _json_response(
                start_response,
                "200 OK",
                {
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "bq_job_id": job_id,
                    "count": len(deals),
                    "deals": deals,
                },
            )

        if path == "/deals" and method == "POST":
            content_len = int(environ.get("CONTENT_LENGTH") or "0")
            raw_req = (
                environ["wsgi.input"].read(content_len) if content_len > 0 else b"{}"
            )  # type: ignore[index]
            req_data = json.loads(raw_req.decode("utf-8"))
            customer_code = str(req_data.get("customer_code", "")).strip()
            region = str(req_data.get("region", "NA")).strip()
            deal_amount_usd = str(req_data.get("deal_amount_usd", "0")).strip()
            deal_notes = str(req_data.get("deal_notes", "")).strip()
            if not customer_code:
                return _json_response(
                    start_response,
                    "400 Bad Request",
                    {"error": "customer_code is required"},
                )

            writer_token = _get_default_sa_token()
            job_id = _run_bq_submit_deal(
                writer_token,
                partner_id=partner_id,
                actor_email=actor_email,
                customer_code=customer_code,
                region=region,
                deal_amount_usd=deal_amount_usd,
                deal_notes=deal_notes,
            )
            _log(
                {
                    "severity": "INFO",
                    "event": "submit_deal",
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "region": region,
                    "deal_amount_usd": deal_amount_usd,
                    "bq_job_id": job_id,
                }
            )
            return _json_response(
                start_response,
                "201 Created",
                {
                    "status": "registered",
                    "partner_id": partner_id,
                    "actor_email": actor_email,
                    "customer_code": customer_code,
                    "bq_job_id": job_id,
                },
            )

        return _json_response(start_response, "404 Not Found", {"error": "not_found"})
    except Exception as exc:  # noqa: BLE001
        _log(
            {
                "severity": "ERROR",
                "event": "request_error",
                "path": path,
                "method": method,
                "partner_id": partner_id,
                "actor_email": actor_email,
                "error": str(exc),
            }
        )
        return _json_response(
            start_response, "500 Internal Server Error", {"error": str(exc)}
        )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    with make_server("0.0.0.0", port, app) as httpd:
        httpd.serve_forever()
