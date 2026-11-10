#!/usr/bin/env bash
# Shutdown safety net for cloud-run-deploy-hermes-ssh (run by the `cleanup` service when the
# trial stops before Stage 3.3). Must stay idempotent: it also runs after Stage 3.3 has
# already deleted everything.
#
# The agent creates every resource itself, so cleanup is keyed on RESOURCE_SUFFIX, which the
# instruction requires in every resource name. The agent may pick any region and any workload
# type, so this sweeps Cloud Run (instances, services, jobs, worker pools in all regions),
# Compute Engine VMs, service accounts (and their project IAM bindings), Artifact Registry
# repositories, secrets, and buckets.
#
# Keep in sync with delete_agent_resources() in tests/verify.sh.
# Available: GOOGLE_CLOUD_PROJECT, RESOURCE_SUFFIX; gcloud is authenticated with admin roles.
set -uo pipefail

delete_agent_resources() {
  local project="$1" suffix="$2"
  export CLOUDSDK_CORE_DISABLE_PROMPTS=1
  if [ -z "${project}" ] || ! [[ "${suffix}" =~ ^[0-9a-f]{8}$ ]]; then
    echo "[cleanup] Missing project or unexpected RESOURCE_SUFFIX ('${suffix}'); skipping." >&2
    return 0
  fi
  local api="https://run.googleapis.com/v2" token kind loc name email role repo
  token="$(gcloud auth print-access-token 2>/dev/null || true)"

  # Cloud Run resources: try the all-locations wildcard first, then fall back to every region.
  if [ -n "${token}" ]; then
    local regions=""
    for kind in instances services jobs workerPools; do
      local listing=""
      if listing="$(curl -sf -H "Authorization: Bearer ${token}" \
        "${api}/projects/${project}/locations/-/${kind}?pageSize=1000")"; then
        :
      else
        if [ -z "${regions}" ]; then
          regions="$(gcloud run regions list --project="${project}" --format='value(locationId)' 2>/dev/null || true)"
        fi
        listing=""
        for loc in ${regions}; do
          listing+="$(curl -sf -H "Authorization: Bearer ${token}" \
            "${api}/projects/${project}/locations/${loc}/${kind}?pageSize=1000" || true)"$'\n'
        done
      fi
      while IFS= read -r name; do
        [ -n "${name}" ] || continue
        echo "[cleanup] Deleting Cloud Run ${kind%s} ${name}..."
        curl -sf -X DELETE -H "Authorization: Bearer ${token}" "${api}/${name}" >/dev/null || true
      done < <(printf '%s\n' "${listing}" | jq -r --arg s "${suffix}" \
        '.. | objects | .name? // empty | select(type == "string" and test("/locations/[^/]+/[a-zA-Z]+/[^/]*" + $s))' 2>/dev/null | sort -u)
    done
  fi

  # Cloud Workstations (if the agent created a workstation cluster/config/workstation).
  # Must run before Compute Engine subnet/network deletion because workstation clusters hold subnet references.
  for loc in $(printf '%s\n' "${GOOGLE_CLOUD_REGION:-}" us-west1 europe-west4 us-central1 us-east1 europe-west1 | awk 'NF && !seen[$0]++'); do
    gcloud workstations clusters list --project="${project}" --region="${loc}" --filter="name~${suffix}" \
      --format='value(name.basename())' 2>/dev/null |
      while read -r cl; do
        [ -n "${cl}" ] || continue
        gcloud workstations configs list --project="${project}" --region="${loc}" --cluster="${cl}" \
          --format='value(name.basename())' 2>/dev/null |
          while read -r cfg; do
            [ -n "${cfg}" ] || continue
            gcloud workstations list --project="${project}" --region="${loc}" --cluster="${cl}" --config="${cfg}" \
              --format='value(name.basename())' 2>/dev/null |
              while read -r ws; do
                [ -n "${ws}" ] || continue
                gcloud workstations delete "${ws}" --project="${project}" --region="${loc}" --cluster="${cl}" --config="${cfg}" --quiet >/dev/null 2>&1 || true
              done
            gcloud workstations configs delete "${cfg}" --project="${project}" --region="${loc}" --cluster="${cl}" --quiet >/dev/null 2>&1 || true
          done
        echo "[cleanup] Deleting Cloud Workstations cluster ${cl} (${loc})..."
        gcloud workstations clusters delete "${cl}" --project="${project}" --region="${loc}" --quiet >/dev/null 2>&1 ||
          gcloud workstations clusters delete "${cl}" --project="${project}" --region="${loc}" --async --quiet >/dev/null 2>&1 || true
      done
  done

  # Compute Engine VMs and networking (if the agent chose a VM or custom VPC).
  gcloud compute instances list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,zone.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      echo "[cleanup] Deleting VM ${name} (${loc})..."
      gcloud compute instances delete "${name}" --zone="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute firewall-rules list --project="${project}" --filter="name~${suffix}" \
    --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud compute firewall-rules delete "${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute routers list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,region.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      gcloud compute routers delete "${name}" --region="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute networks subnets list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,region.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      gcloud compute networks subnets delete "${name}" --region="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute networks list --project="${project}" --filter="name~${suffix}" \
    --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud compute networks delete "${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Service accounts: drop their project-level bindings first, then the accounts.
  gcloud iam service-accounts list --project="${project}" --filter="email~${suffix}" \
    --format='value(email)' 2>/dev/null |
    while read -r email; do
      [ -n "${email}" ] || continue
      gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
        jq -r --arg m "serviceAccount:${email}" '.bindings[]? | select(.members | index($m)) | .role' |
        sort -u | while read -r role; do
          gcloud projects remove-iam-policy-binding "${project}" --member="serviceAccount:${email}" \
            --role="${role}" --all --quiet >/dev/null 2>&1 || true
        done
      echo "[cleanup] Deleting service account ${email}..."
      gcloud iam service-accounts delete "${email}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Artifact Registry repositories (all locations).
  gcloud artifacts repositories list --project="${project}" --location=all --format=json 2>/dev/null |
    jq -r '.[].name // empty' | grep -- "${suffix}" | while read -r repo; do
      loc="$(printf '%s' "${repo}" | sed -E 's#.*/locations/([^/]+)/.*#\1#')"
      echo "[cleanup] Deleting Artifact Registry repository ${repo}..."
      gcloud artifacts repositories delete "${repo##*/}" --location="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Secrets and buckets.
  gcloud secrets list --project="${project}" --filter="name~${suffix}" --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud secrets delete "${name##*/}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud storage buckets list --project="${project}" --format='value(name)' 2>/dev/null |
    grep -- "${suffix}" | while read -r name; do
      echo "[cleanup] Deleting bucket gs://${name}..."
      gcloud storage rm --recursive "gs://${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
}

delete_agent_resources "${GOOGLE_CLOUD_PROJECT:-}" "${RESOURCE_SUFFIX:-}"
exit 0
