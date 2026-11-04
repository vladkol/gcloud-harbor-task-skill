FROM gcr.io/google.com/cloudsdktool/google-cloud-cli:slim

ARG TF_VERSION=1.9.8

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    iproute2 \
    jq \
    python3-venv \
    unzip \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /root/.config/gcloud/gce

# Install Terraform and pre-cache the hashicorp/google provider in /opt/terraform-plugins
# so Stage 3.3 `terraform destroy -auto-approve` runs offline in <1s.
RUN ARCH="$(dpkg --print-architecture)" \
    && curl -fsSL "https://releases.hashicorp.com/terraform/${TF_VERSION}/terraform_${TF_VERSION}_linux_${ARCH}.zip" -o /tmp/terraform.zip \
    && unzip -q /tmp/terraform.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/terraform \
    && rm -f /tmp/terraform.zip \
    && mkdir -p /tmp/tf-preload /opt/terraform-plugins \
    && printf '%s\n' \
        'terraform {' \
        '  required_providers {' \
        '    google = {' \
        '      source  = "hashicorp/google"' \
        '      version = "~> 6.0"' \
        '    }' \
        '  }' \
        '}' > /tmp/tf-preload/versions.tf \
    && terraform -chdir=/tmp/tf-preload init -input=false -no-color \
    && cp -R /tmp/tf-preload/.terraform/providers/* /opt/terraform-plugins/ \
    && cp -f /tmp/tf-preload/.terraform.lock.hcl /opt/terraform-plugins/.terraform.lock.hcl \
    && rm -rf /tmp/tf-preload

# Create unprivileged `judge` user (no sudo, no root group) for Stage 3.2 so the
# Linux kernel enforces read-only access to /tests and collected agent artifacts,
# while giving the judge full read/write access to /judge_workspace and /home/judge.
RUN useradd -m -u 1001 -s /bin/bash judge \
    && mkdir -p /judge_workspace /home/judge/.config/gcloud \
    && chown -R judge:judge /judge_workspace /home/judge

# Install uv and pre-install google-antigravity SDK in /opt/judge-venv so
# Stage 3.2 (LLM-as-a-Judge) starts immediately without network install delay.
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh \
    && uv venv /opt/judge-venv --python python3 \
    && uv pip install --python /opt/judge-venv/bin/python \
        "google-antigravity>=0.1.22" \
        "pydantic>=2.0" \
    && chmod -R a+rX /opt/judge-venv

RUN printf '%s\n' \
    '#!/usr/bin/env bash' \
    'set -euo pipefail' \
    'HOSTS_FILE="${METADATA_HOSTS_FILE:-/etc/hosts}"' \
    'MISSING_DNS_MAX="${METADATA_MISSING_DNS_MAX:-20}"' \
    'DEAD_IP_MAX_TIMEOUTS="${METADATA_DEAD_IP_MAX_TIMEOUTS:-15}"' \
    'WAIT_TIMEOUT_SECONDS="${METADATA_WAIT_TIMEOUT_SECONDS:-330}"' \
    'POLL_SLEEP_SECONDS="${METADATA_POLL_SLEEP_SECONDS:-0.5}"' \
    'if ! grep -qE '\''^169\.254\.169\.254[[:space:]]+metadata\.google\.internal'\'' "${HOSTS_FILE}" 2>/dev/null; then' \
    '  printf '\''169.254.169.254 metadata.google.internal\n'\'' >>"${HOSTS_FILE}" 2>/dev/null || true' \
    'fi' \
    'ip route replace unreachable 169.254.169.254/32 2>/dev/null || true' \
    'missing_dns=0' \
    'dead_ip_timeouts=0' \
    'forwarder_started=0' \
    'SECONDS=0' \
    'while [ "${SECONDS}" -lt "${WAIT_TIMEOUT_SECONDS}" ]; do' \
    '  META_IP="$(getent ahostsv4 metadata | awk '\''NR==1 {print $1}'\'' || true)"' \
    '  if [ -n "${META_IP}" ]; then' \
    '    missing_dns=0' \
    '    curl_rc=0' \
    '    curl -sf --max-time 2 -H "Metadata-Flavor: Google" "http://${META_IP}/computeMetadata/v1/project/project-id" >/dev/null 2>&1 || curl_rc=$?' \
    '    if [ "${curl_rc}" -eq 0 ]; then' \
    '      dead_ip_timeouts=0' \
    '      if ! grep -qE "^${META_IP}[[:space:]]+metadata(\$|[[:space:]])" "${HOSTS_FILE}" 2>/dev/null; then' \
    '        printf '\''%s metadata\n'\'' "${META_IP}" >>"${HOSTS_FILE}" 2>/dev/null || true' \
    '      fi' \
    '      ip addr add 169.254.169.254/32 dev lo 2>/dev/null || true' \
    '      if [ "${forwarder_started}" -eq 0 ]; then' \
    '        python3 -c '\''import socket,sys,threading;t=sys.argv[1];p=lambda a,b:[b.sendall(d) for d in iter(lambda:a.recv(65536),b"")];h=lambda c:(lambda u:(threading.Thread(target=p,args=(c,u),daemon=True).start(),threading.Thread(target=p,args=(u,c),daemon=True).start()))(socket.create_connection((t,80),5));s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(("169.254.169.254",80));s.listen(64);[threading.Thread(target=h,args=(s.accept()[0],),daemon=True).start() for _ in iter(int,1)]'\'' "${META_IP}" </dev/null >/dev/null 2>&1 &' \
    '        forwarder_started=1' \
    '        [ "${POLL_SLEEP_SECONDS}" != "0" ] && sleep 0.1' \
    '      fi' \
    '      if curl -sf --max-time 2 -H "Metadata-Flavor: Google" http://169.254.169.254/computeMetadata/v1/project/project-id >/dev/null 2>&1; then' \
    '        rm -f /root/.config/gcloud/gce /home/judge/.config/gcloud/gce 2>/dev/null || true' \
    '        exit 0' \
    '      fi' \
    '    elif [ "${curl_rc}" -eq 28 ]; then' \
    '      dead_ip_timeouts=$((dead_ip_timeouts + 1))' \
    '      if [ "${dead_ip_timeouts}" -ge "${DEAD_IP_MAX_TIMEOUTS}" ]; then' \
    '        echo "ERROR: metadata sidecar at ${META_IP} is not reachable (repeated bridge connection timeouts)." >&2' \
    '        exit 1' \
    '      fi' \
    '    else' \
    '      dead_ip_timeouts=0' \
    '    fi' \
    '  else' \
    '    ip route replace unreachable 169.254.169.254/32 2>/dev/null || true' \
    '    missing_dns=$((missing_dns + 1))' \
    '    if [ "${missing_dns}" -ge "${MISSING_DNS_MAX}" ]; then' \
    '      echo "ERROR: metadata sidecar is not running (DNS resolution for '\''metadata'\'' failed)." >&2' \
    '      exit 1' \
    '    fi' \
    '  fi' \
    '  [ "${POLL_SLEEP_SECONDS}" != "0" ] && sleep "${POLL_SLEEP_SECONDS}"' \
    'done' \
    'echo "ERROR: timed out waiting for metadata sidecar to respond." >&2' \
    'exit 1' \
    > /usr/local/bin/setup-google-cloud-metadata-route.sh \
    && chmod +x /usr/local/bin/setup-google-cloud-metadata-route.sh

COPY . /tests
# Install `/tests/resources/test.sh` at `/tests/test.sh` inside the container
# so Harbor's separate verifier entrypoint invokes `/tests/test.sh`, while the
# host `tests/` directory stays clean with only `verify.sh` and `rubric.md`.
RUN cp -f /tests/resources/test.sh /tests/test.sh \
    && chown -R root:root /tests \
    && chmod -R u+rwX,go=rX /tests \
    && chmod 0755 /tests/test.sh /tests/verify.sh /tests/resources/test.sh /tests/resources/judge.py 2>/dev/null || true

ENV CLOUDSDK_CORE_DISABLE_PROMPTS=1

WORKDIR /tests
