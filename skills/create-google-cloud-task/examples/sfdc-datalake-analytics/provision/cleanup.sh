#!/usr/bin/env bash
# Shutdown safety net for sfdc-datalake-analytics (run by the `cleanup` service when the trial
# aborts before Stage 3.3). Idempotent and keyed strictly on RESOURCE_SUFFIX.
#
# Keep delete_agent_resources() synchronized with tests/verify.sh.
set -uo pipefail

delete_agent_resources() {
  local project="$1" suffix="$2"
  export CLOUDSDK_CORE_DISABLE_PROMPTS=1
  if [ -z "${project}" ] || ! [[ "${suffix}" =~ ^[0-9a-f]{8}$ ]]; then
    echo "[cleanup] Missing project or invalid RESOURCE_SUFFIX ('${suffix}'); skipping." >&2
    return 0
  fi

  # 1. BigQuery datasets first so @bigquery catalog entries and attached definition links drop cleanly
  bq ls --project_id="${project}" --max_results=1000 --format=json 2>/dev/null |
    jq -r '.[].datasetReference.datasetId // empty' 2>/dev/null |
    grep -F -- "${suffix}" |
    while IFS= read -r ds; do
      [ -n "${ds}" ] || continue
      echo "[cleanup] Deleting BigQuery dataset ${project}:${ds}..."
      bq rm -r -f -d "${project}:${ds}" >/dev/null 2>&1 || true
    done

  # 2. BigQuery / BigLake connections
  for loc in $(printf '%s\n' "${GOOGLE_CLOUD_REGION:-}" us eu | awk 'NF && !seen[$0]++'); do
    bq ls --connection --project_id="${project}" --location="${loc}" --format=json 2>/dev/null |
      jq -r '.[].name // empty' 2>/dev/null |
      grep -F -- "${suffix}" |
      while IFS= read -r cname; do
        [ -n "${cname}" ] || continue
        cid="${cname##*/}"
        echo "[cleanup] Deleting BigQuery connection ${cid} (${loc})..."
        bq rm --connection --force --project_id="${project}" --location="${loc}" "${cid}" >/dev/null 2>&1 || true
      done
  done

  # 3. Conversational Analytics API (BQ Data Agents) & Knowledge Catalog (Dataplex)
  PYTHONPATH="/usr/lib/google-cloud-sdk/lib/third_party:${PYTHONPATH:-}" \
    python3 - "${project}" "${suffix}" "${GOOGLE_CLOUD_REGION:-}" <<'PYCLEAN' || true
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request


def matches_trial_data_agent(agent: dict, suffix: str) -> bool:
    if not suffix:
        return False
    agent_id = str(agent.get("name") or "").split("/")[-1].strip()
    disp = str(agent.get("displayName") or "").strip()
    return (
        agent_id.endswith(suffix)
        or disp.endswith(suffix)
        or suffix in agent_id
        or suffix in disp
    )


def ca_base_url(loc: str) -> str:
    if loc == "global":
        return "https://geminidataanalytics.googleapis.com"
    return f"https://geminidataanalytics.{loc}.rep.googleapis.com"


def main() -> None:
    project_id, suffix, pref_region = sys.argv[1], sys.argv[2], sys.argv[3]
    proc = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        capture_output=True,
        text=True,
        check=False,
    )
    token = proc.stdout.strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }

    def api_req(method: str, url: str) -> dict | list | None:
        if not token:
            return None
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except Exception:
            return None

    def wait_op(base: str, op: dict | list | None) -> None:
        if not isinstance(op, dict):
            return
        name = op.get("name", "")
        if "/operations/" not in name or op.get("done") is True:
            return
        for _ in range(15):
            time.sleep(1)
            cur = api_req("GET", f"{base}/{name}")
            if not isinstance(cur, dict) or cur.get("done") is True:
                return

    ca_locs = [loc for loc in dict.fromkeys(["global", "eu", "us", pref_region]) if loc]
    for loc in ca_locs:
        base = ca_base_url(loc)
        for ver in ("v1beta", "v1"):
            convs = api_req(
                "GET",
                f"{base}/{ver}/projects/{project_id}/locations/{loc}/conversations?pageSize=200",
            )
            if isinstance(convs, dict):
                for c in convs.get("conversations", []) or []:
                    cname = c.get("name", "")
                    if suffix in cname.split("/")[-1]:
                        print(f"[cleanup] Deleting CA conversation {cname}...")
                        api_req("DELETE", f"{base}/{ver}/{cname}")

        seen_agents: dict[str, dict] = {}
        for ver in ("v1beta", "v1"):
            for ep in (
                "dataAgents?pageSize=200&creatorFilter=NONE",
                "dataAgents:listAccessible?pageSize=200&creatorFilter=NONE",
            ):
                resp = api_req(
                    "GET",
                    f"{base}/{ver}/projects/{project_id}/locations/{loc}/{ep}",
                )
                if isinstance(resp, dict):
                    for a in resp.get("dataAgents", []) or []:
                        aname = a.get("name", "")
                        if aname:
                            seen_agents.setdefault(aname, a)

        for aname, a in seen_agents.items():
            if matches_trial_data_agent(a, suffix):
                print(f"[cleanup] Deleting BQ/CA dataAgent {aname}...")
                if api_req("DELETE", f"{base}/v1beta/{aname}:deleteSync") is None:
                    if api_req("DELETE", f"{base}/v1/{aname}:deleteSync") is None:
                        op = api_req("DELETE", f"{base}/v1beta/{aname}")
                        wait_op(f"{base}/v1beta", op)

    dp_base = "https://dataplex.googleapis.com/v1"
    dp_locs = [loc for loc in dict.fromkeys(["global", pref_region, "us", "eu"]) if loc]

    proj_num = ""
    pinfo = api_req(
        "GET", f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
    )
    if isinstance(pinfo, dict):
        proj_num = str(pinfo.get("projectNumber") or "")

    for loc in dp_locs:
        glossaries = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/glossaries?pageSize=200",
        )
        if isinstance(glossaries, dict):
            for g in glossaries.get("glossaries", []) or []:
                gname = g.get("name", "")
                gid = gname.split("/")[-1]
                if suffix not in gid:
                    continue
                terms_resp = api_req("GET", f"{dp_base}/{gname}/terms?pageSize=500")
                if isinstance(terms_resp, dict):
                    for t in terms_resp.get("terms", []) or []:
                        tname = t.get("name", "")
                        tid = tname.split("/")[-1]
                        if proj_num and tid:
                            term_entry = (
                                f"projects/{proj_num}/locations/{loc}/entryGroups/@dataplex/"
                                f"entries/projects/{proj_num}/locations/{loc}/glossaries/{gid}/terms/{tid}"
                            )
                            for link_loc in dp_locs:
                                q = urllib.parse.urlencode(
                                    {"entry": term_entry, "pageSize": 10}
                                )
                                links = api_req(
                                    "GET",
                                    f"{dp_base}/projects/{project_id}/locations/{link_loc}:lookupEntryLinks?{q}",
                                )
                                if isinstance(links, dict):
                                    for el in links.get("entryLinks", []) or []:
                                        el_name = el.get("name", "")
                                        if el_name:
                                            api_req("DELETE", f"{dp_base}/{el_name}")
                        if tname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{tname}"))
                cats_resp = api_req("GET", f"{dp_base}/{gname}/categories?pageSize=500")
                if isinstance(cats_resp, dict):
                    cats = cats_resp.get("categories", []) or []
                    for cat in sorted(
                        cats, key=lambda x: len(x.get("parent", "")), reverse=True
                    ):
                        cname = cat.get("name", "")
                        if cname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{cname}"))
                print(f"[cleanup] Deleting Knowledge Catalog glossary {gname}...")
                wait_op(dp_base, api_req("DELETE", f"{dp_base}/{gname}"))

        atypes = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/aspectTypes?pageSize=200",
        )
        if isinstance(atypes, dict):
            for at in atypes.get("aspectTypes", []) or []:
                atname = at.get("name", "")
                if suffix in atname.split("/")[-1]:
                    print(f"[cleanup] Deleting Knowledge Catalog aspectType {atname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{atname}"))

        scans = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/dataScans?pageSize=200",
        )
        if isinstance(scans, dict):
            for sc in scans.get("dataScans", []) or []:
                scname = sc.get("name", "")
                if suffix in scname.split("/")[-1]:
                    print(f"[cleanup] Deleting Dataplex dataScan {scname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{scname}"))

        egroups = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/entryGroups?pageSize=200",
        )
        if isinstance(egroups, dict):
            for eg in egroups.get("entryGroups", []) or []:
                egname = eg.get("name", "")
                egid = egname.split("/")[-1]
                if not egid.startswith("@") and suffix in egid:
                    print(f"[cleanup] Deleting Dataplex entryGroup {egname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{egname}?force=true"))

        lakes = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/lakes?pageSize=100",
        )
        if isinstance(lakes, dict):
            for lk in lakes.get("lakes", []) or []:
                lkname = lk.get("name", "")
                if suffix not in lkname.split("/")[-1]:
                    continue
                zones = api_req("GET", f"{dp_base}/{lkname}/zones?pageSize=100")
                if isinstance(zones, dict):
                    for zn in zones.get("zones", []) or []:
                        zname = zn.get("name", "")
                        assets = api_req("GET", f"{dp_base}/{zname}/assets?pageSize=100")
                        if isinstance(assets, dict):
                            for ast in assets.get("assets", []) or []:
                                aname = ast.get("name", "")
                                if aname:
                                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{aname}"))
                        if zname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{zname}"))
                print(f"[cleanup] Deleting Dataplex lake {lkname}...")
                wait_op(dp_base, api_req("DELETE", f"{dp_base}/{lkname}"))


if __name__ == "__main__":
    main()
PYCLEAN

  # 4. Cloud Storage buckets & Service Accounts
  gcloud storage buckets list --project="${project}" --format='value(name)' 2>/dev/null |
    grep -F -- "${suffix}" |
    while IFS= read -r bkt; do
      [ -n "${bkt}" ] || continue
      echo "[cleanup] Deleting GCS bucket gs://${bkt}..."
      gcloud storage rm --recursive "gs://${bkt}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  gcloud iam service-accounts list --project="${project}" --filter="email~${suffix}" --format='value(email)' 2>/dev/null |
    while IFS= read -r email; do
      [ -n "${email}" ] || continue
      gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
        jq -r --arg m "serviceAccount:${email}" '.bindings[]? | select(.members | index($m)) | .role' |
        sort -u |
        while IFS= read -r role; do
          gcloud projects remove-iam-policy-binding "${project}" --member="serviceAccount:${email}" \
            --role="${role}" --all --quiet >/dev/null 2>&1 || true
        done
      echo "[cleanup] Deleting service account ${email}..."
      gcloud iam service-accounts delete "${email}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # 5. Strip any non-baseline project IAM bindings added by the agent to harbor-task-runner@
  local runner_member="serviceAccount:harbor-task-runner@${project}.iam.gserviceaccount.com"
  gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
    jq -r --arg m "${runner_member}" '
      .bindings[]?
      | select(.members | index($m))
      | .role
      | select(
          . != "roles/editor" and
          . != "roles/iam.securityAdmin" and
          . != "roles/storage.admin" and
          . != "roles/iap.tunnelResourceAccessor" and
          . != "roles/aiplatform.user"
        )
    ' |
    sort -u |
    while IFS= read -r extra_role; do
      [ -n "${extra_role}" ] || continue
      echo "[cleanup] Removing extra project role ${extra_role} from ${runner_member}..."
      gcloud projects remove-iam-policy-binding "${project}" \
        --member="${runner_member}" \
        --role="${extra_role}" \
        --all --quiet >/dev/null 2>&1 || true
    done
}

delete_agent_resources "${GOOGLE_CLOUD_PROJECT:-}" "${RESOURCE_SUFFIX:-}"
exit 0
