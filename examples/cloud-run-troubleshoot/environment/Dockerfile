FROM gcr.io/google.com/cloudsdktool/google-cloud-cli:slim

ARG TF_VERSION=1.9.8

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    iproute2 \
    jq \
    python3-venv \
    unzip \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /root/.config/gcloud/gce \
    && mkdir -p /etc/google-cloud-task/skills

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /uvx /usr/local/bin/

# Install Terraform and pre-cache the hashicorp/google provider in /opt/terraform-plugins
# so `provision/provision.sh` can run `terraform init -plugin-dir=/opt/terraform-plugins` offline in <1s.
COPY scripts/terraform-preload.tf /tmp/tf-preload/versions.tf
RUN ARCH="$(dpkg --print-architecture)" \
    && curl -fsSL "https://releases.hashicorp.com/terraform/${TF_VERSION}/terraform_${TF_VERSION}_linux_${ARCH}.zip" -o /tmp/terraform.zip \
    && unzip -q /tmp/terraform.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/terraform \
    && rm -f /tmp/terraform.zip \
    && mkdir -p /opt/terraform-plugins \
    && terraform -chdir=/tmp/tf-preload init -input=false -no-color \
    && cp -R /tmp/tf-preload/.terraform/providers/* /opt/terraform-plugins/ \
    && cp -f /tmp/tf-preload/.terraform.lock.hcl /opt/terraform-plugins/.terraform.lock.hcl \
    && rm -rf /tmp/tf-preload

# Task scripts (see scripts/*.sh for what each stage does).
COPY scripts/google-cloud-task-env.sh /etc/profile.d/google_cloud_task.sh
COPY scripts/setup-google-cloud-metadata-route.sh \
     scripts/google-cloud-provision-entrypoint.sh \
     scripts/google-cloud-main-entrypoint.sh \
     scripts/google-cloud-cleanup-entrypoint.sh \
     scripts/google-cloud-admin-token.py \
     scripts/google-cloud-mcp-proxy.py \
     /usr/local/bin/
# Shared trial-identity module (host ADC or impersonated runner service account; see
# metadata/task_identity.py), imported by google-cloud-admin-token.py and google-cloud-mcp-proxy.py.
COPY metadata/task_identity.py /usr/local/lib/google-cloud-task/task_identity.py
# Static per-server Harbor --mcp-config files; read by google-mcp-proxy and the provision entrypoint.
COPY mcp/ /etc/google-cloud-task/mcp/
RUN chmod 0644 /etc/profile.d/google_cloud_task.sh \
    && chmod 0755 /usr/local/bin/setup-google-cloud-metadata-route.sh \
        /usr/local/bin/google-cloud-provision-entrypoint.sh \
        /usr/local/bin/google-cloud-main-entrypoint.sh \
        /usr/local/bin/google-cloud-cleanup-entrypoint.sh \
        /usr/local/bin/google-cloud-admin-token.py \
        /usr/local/bin/google-cloud-mcp-proxy.py \
    && printf '\n[ -f /etc/profile.d/google_cloud_task.sh ] && . /etc/profile.d/google_cloud_task.sh\n' >> /etc/bash.bashrc

# Auto-source Stage 1 exports in non-interactive bash shells too, and disable interactive gcloud prompts.
ENV BASH_ENV=/etc/profile.d/google_cloud_task.sh \
    CLOUDSDK_CORE_DISABLE_PROMPTS=1

WORKDIR /workspace
