#!/usr/bin/env bash
# Exposes 169.254.169.254:80 (and :53) on `lo` via a local intra-subnet forwarder to the
# `metadata` sidecar (`${META_IP}:80`) on the per-trial bridge network and waits until it
# answers, so gcloud never caches a negative /root/.config/gcloud/gce result while the
# metadata server is still starting.
#
# Keeping `unreachable 169.254.169.254/32` in the main routing table and forwarding on `lo`
# to `${META_IP}:80` guarantees:
#   1. Host GCE metadata at 169.254.169.254 is never reachable on `eth0`.
#   2. Bridge traffic uses intra-subnet `${META_IP}`, avoiding Podman `netavark` MASQUERADE SNAT.
#   3. When `/run/google-cloud-stage-cap` exists (Stage 1 `provision`), every forwarded HTTP
#      request automatically carries `X-Metadata-Stage-Cap` for cryptographic stage auth.
set -euo pipefail

HOSTS_FILE="${METADATA_HOSTS_FILE:-/etc/hosts}"
RESOLV_CONF="${METADATA_RESOLV_CONF:-/etc/resolv.conf}"
STAGE_CAP_FILE="${METADATA_STAGE_CAP_FILE:-/run/google-cloud-stage-cap}"
ERROR_LOG_FILE="${METADATA_ERROR_LOG:-/handoff/metadata_error.log}"
MISSING_DNS_MAX="${METADATA_MISSING_DNS_MAX:-20}"
DEAD_IP_MAX_TIMEOUTS="${METADATA_DEAD_IP_MAX_TIMEOUTS:-15}"
WAIT_TIMEOUT_SECONDS="${METADATA_WAIT_TIMEOUT_SECONDS:-330}"
POLL_SLEEP_SECONDS="${METADATA_POLL_SLEEP_SECONDS:-0.5}"

# Ensure metadata.google.internal resolves to 169.254.169.254 via /etc/hosts in every
# container (provision, main, verifier) so gcloud/Go/Python never query DNS for it.
if ! grep -qE '^169\.254\.169\.254[[:space:]]+metadata\.google\.internal' "${HOSTS_FILE}" 2>/dev/null; then
  printf '169.254.169.254 metadata.google.internal\n' >>"${HOSTS_FILE}" 2>/dev/null || true
fi

# Ensure public DNS fallback in /etc/resolv.conf for GCE/Cloud Build VMs where the host
# resolver is 169.254.169.254:53.
for ns in 8.8.8.8 8.8.4.4; do
  if ! grep -qE "^nameserver[[:space:]]+${ns}\$" "${RESOLV_CONF}" 2>/dev/null; then
    printf 'nameserver %s\n' "${ns}" >>"${RESOLV_CONF}" 2>/dev/null || true
  fi
done

# Permanently block direct routing of 169.254.169.254/32 on eth0; local `lo` (`table local`)
# takes precedence once `start_loopback_forwarder` binds 169.254.169.254/32 on `lo`.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true

start_loopback_forwarder() {
  local target_ip="$1"
  ip addr add 169.254.169.254/32 dev lo 2>/dev/null || true
  python3 -c '
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import threading

target_ip = sys.argv[1]
cap_path = Path(sys.argv[2])
stage_cap = ""
if cap_path.is_file():
    try:
        stage_cap = cap_path.read_text(encoding="utf-8").strip()
    except OSError:
        stage_cap = ""

dns_upstreams = (("8.8.8.8", 53), ("8.8.4.4", 53))
hop_headers = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass

def start_dns():
    try:
        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp_sock.bind(("169.254.169.254", 53))
    except OSError:
        return

    def handle_udp(data, addr):
        for up in dns_upstreams:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(3.0)
                    s.sendto(data, up)
                    resp, _ = s.recvfrom(4096)
                udp_sock.sendto(resp, addr)
                return
            except OSError:
                continue

    def udp_loop():
        while True:
            try:
                data, addr = udp_sock.recvfrom(4096)
                threading.Thread(target=handle_udp, args=(data, addr), daemon=True).start()
            except OSError:
                break

    threading.Thread(target=udp_loop, daemon=True).start()

    try:
        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp_sock.bind(("169.254.169.254", 53))
        tcp_sock.listen(64)
    except OSError:
        return

    def handle_tcp(client):
        for up in dns_upstreams:
            try:
                remote = socket.create_connection(up, timeout=4.0)
                threading.Thread(target=pipe, args=(client, remote), daemon=True).start()
                threading.Thread(target=pipe, args=(remote, client), daemon=True).start()
                return
            except OSError:
                continue
        try:
            client.close()
        except OSError:
            pass

    def tcp_loop():
        while True:
            try:
                c, _ = tcp_sock.accept()
                threading.Thread(target=handle_tcp, args=(c,), daemon=True).start()
            except OSError:
                break

    threading.Thread(target=tcp_loop, daemon=True).start()

start_dns()

if stage_cap:
    class ForwardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _forward(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            fwd_headers = {
                k: v for k, v in self.headers.items() if k.lower() not in hop_headers
            }
            fwd_headers["X-Metadata-Stage-Cap"] = stage_cap
            fwd_headers["Connection"] = "close"
            conn = http.client.HTTPConnection(target_ip, 80, timeout=30)
            try:
                conn.request(self.command, self.path, body=body or None, headers=fwd_headers)
                resp = conn.getresponse()
                resp_body = resp.read()
                upstream_len = resp.getheader("Content-Length")
            except OSError as exc:
                msg = f"Metadata upstream error: {exc}\n".encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(msg)
                return
            finally:
                conn.close()

            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in hop_headers or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            content_len = (
                upstream_len
                if self.command == "HEAD" and upstream_len is not None
                else str(len(resp_body))
            )
            self.send_header("Content-Length", content_len)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(resp_body)

        do_GET = _forward
        do_HEAD = _forward
        do_POST = _forward
        do_PUT = _forward
        do_DELETE = _forward

    class ReusableHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    try:
        httpd = ReusableHTTPServer(("169.254.169.254", 80), ForwardHandler)
    except OSError:
        sys.exit(0)
    httpd.serve_forever()
else:
    def handle_http(client):
        try:
            upstream = socket.create_connection((target_ip, 80), timeout=5)
        except OSError:
            client.close()
            return
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("169.254.169.254", 80))
    except OSError:
        sys.exit(0)
    srv.listen(64)
    while True:
        try:
            c, _ = srv.accept()
            threading.Thread(target=handle_http, args=(c,), daemon=True).start()
        except OSError:
            break
' "${target_ip}" "${STAGE_CAP_FILE}" </dev/null >/dev/null 2>&1 &
}

cap_header_args=()
if [ -f "${STAGE_CAP_FILE}" ]; then
  stage_cap_val="$(tr -d ' \n' <"${STAGE_CAP_FILE}" 2>/dev/null || true)"
  if [ -n "${stage_cap_val}" ]; then
    cap_header_args=(-H "X-Metadata-Stage-Cap: ${stage_cap_val}")
  fi
  unset stage_cap_val
fi

dump_metadata_error() {
  [ -s "${ERROR_LOG_FILE}" ] && cat "${ERROR_LOG_FILE}" >&2 || true
}

missing_dns=0
dead_ip_timeouts=0
forwarder_started=0
forwarder_checks=0
SECONDS=0
while [ "${SECONDS}" -lt "${WAIT_TIMEOUT_SECONDS}" ]; do
  if [ -s "${ERROR_LOG_FILE}" ]; then
    echo "ERROR: metadata sidecar failed during startup:" >&2
    dump_metadata_error
    exit 1
  fi
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  if [ -n "${META_IP}" ]; then
    missing_dns=0
    expected_proj="${GOOGLE_CLOUD_PROJECT:-${GCLOUD_PROJECT:-}}"
    curl_rc=0
    curl -sf --max-time 2 -H "Metadata-Flavor: Google" ${cap_header_args[@]+"${cap_header_args[@]}"} \
      "http://${META_IP}/computeMetadata/v1/project/project-id" >/dev/null 2>&1 || curl_rc=$?
    if [ "${curl_rc}" -eq 0 ]; then
      dead_ip_timeouts=0
      # Only cache `metadata` (and `google-mcp-proxy`) in /etc/hosts AFTER HTTP readiness succeeds;
      # caching before readiness would mask container exit in subsequent `getent` checks.
      if ! grep -qE "^${META_IP}[[:space:]]+metadata(\$|[[:space:]])" "${HOSTS_FILE}" 2>/dev/null; then
        printf '%s metadata\n' "${META_IP}" >>"${HOSTS_FILE}" 2>/dev/null || true
      fi
      PROXY_IP="$(getent ahostsv4 google-mcp-proxy | awk 'NR==1 {print $1}' || true)"
      if [ -n "${PROXY_IP}" ] && ! grep -qE "^${PROXY_IP}[[:space:]]+google-mcp-proxy(\$|[[:space:]])" "${HOSTS_FILE}" 2>/dev/null; then
        printf '%s google-mcp-proxy\n' "${PROXY_IP}" >>"${HOSTS_FILE}" 2>/dev/null || true
      fi
      ip addr add 169.254.169.254/32 dev lo 2>/dev/null || true
      if [ "${forwarder_started}" -eq 0 ]; then
        start_loopback_forwarder "${META_IP}"
        forwarder_started=1
        [ "${POLL_SLEEP_SECONDS}" != "0" ] && sleep 0.1
      fi
      if got_proj="$(curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
        http://169.254.169.254/computeMetadata/v1/project/project-id 2>/dev/null)" &&
        { [ -z "${expected_proj}" ] || [ "${got_proj}" = "${expected_proj}" ]; } &&
        curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
          http://metadata.google.internal/computeMetadata/v1/project/numeric-project-id >/dev/null 2>&1; then
        rm -f /root/.config/gcloud/gce /home/judge/.config/gcloud/gce 2>/dev/null || true
        exit 0
      fi
      forwarder_checks=$((forwarder_checks + 1))
      if [ "${forwarder_checks}" -ge 10 ]; then
        echo "ERROR: metadata sidecar is responding at ${META_IP}, but local 169.254.169.254 forwarder did not become ready." >&2
        exit 1
      fi
    elif [ "${curl_rc}" -eq 28 ]; then
      # A live sidecar still bootstrapping IAM returns instant ECONNREFUSED (rc=7); repeated
      # intra-subnet connect timeouts (rc=28) mean the container IP is gone/unreachable.
      dead_ip_timeouts=$((dead_ip_timeouts + 1))
      if [ "${dead_ip_timeouts}" -ge "${DEAD_IP_MAX_TIMEOUTS}" ]; then
        echo "ERROR: metadata sidecar at ${META_IP} is not reachable (repeated bridge connection timeouts)." >&2
        dump_metadata_error
        exit 1
      fi
    else
      dead_ip_timeouts=0
    fi
  else
    ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
    missing_dns=$((missing_dns + 1))
    if [ "${missing_dns}" -ge "${MISSING_DNS_MAX}" ]; then
      echo "ERROR: metadata sidecar is not running (DNS resolution for 'metadata' failed)." >&2
      dump_metadata_error
      exit 1
    fi
  fi
  [ "${POLL_SLEEP_SECONDS}" != "0" ] && sleep "${POLL_SLEEP_SECONDS}"
done

echo "ERROR: timed out waiting for metadata sidecar to respond." >&2
dump_metadata_error
exit 1
