#!/usr/bin/env bash
# Routes 169.254.169.254/32 to the `metadata` sidecar on the per-trial bridge network
# and waits until it answers, so gcloud never caches a negative
# /root/.config/gcloud/gce result while the metadata server is still starting.
# Waits up to 6 minutes: with GOOGLE_TASK_RUNNER_SA=auto the first trial in a project creates
# and grants the runner service account before the sidecar starts answering.
set -euo pipefail

# Ensure metadata.google.internal resolves to 169.254.169.254 via /etc/hosts in every
# container (provision, main, verifier) so gcloud/Go/Python never query DNS for it.
if ! grep -qE '^169\.254\.169\.254[[:space:]]+metadata\.google\.internal' /etc/hosts 2>/dev/null; then
  printf '169.254.169.254 metadata.google.internal\n' >>/etc/hosts 2>/dev/null || true
fi

# Ensure public DNS fallback in /etc/resolv.conf for GCE/Cloud Build VMs where the host
# resolver is 169.254.169.254:53.
for ns in 8.8.8.8 8.8.4.4; do
  if ! grep -qE "^nameserver[[:space:]]+${ns}\$" /etc/resolv.conf 2>/dev/null; then
    printf 'nameserver %s\n' "${ns}" >>/etc/resolv.conf 2>/dev/null || true
  fi
done

# Block direct access to the host GCE metadata server while waiting for the sidecar.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true

start_loopback_forwarder() {
  local target_ip="$1"
  ip addr add 169.254.169.254/32 dev lo 2>/dev/null || true
  python3 -c '
import socket, sys, threading

target_ip = sys.argv[1]
dns_upstreams = (("8.8.8.8", 53), ("8.8.4.4", 53))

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

def handle_http(client):
    try:
        upstream = socket.create_connection((target_ip, 80), timeout=5)
    except OSError:
        client.close()
        return
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()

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
' "${target_ip}" </dev/null >/dev/null 2>&1 &
}

dump_metadata_error() {
  [ -s /handoff/metadata_error.log ] && cat /handoff/metadata_error.log >&2 || true
}

missing_dns=0
blocked_route=0
for _ in $(seq 1 720); do
  if [ -s /handoff/metadata_error.log ]; then
    echo "ERROR: metadata sidecar failed during startup:" >&2
    dump_metadata_error
    exit 1
  fi
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  if [ -n "${META_IP}" ]; then
    missing_dns=0
    if ! grep -qE "^${META_IP}[[:space:]]+metadata(\$|[[:space:]])" /etc/hosts 2>/dev/null; then
      printf '%s metadata\n' "${META_IP}" >>/etc/hosts 2>/dev/null || true
    fi
    PROXY_IP="$(getent ahostsv4 google-mcp-proxy | awk 'NR==1 {print $1}' || true)"
    if [ -n "${PROXY_IP}" ] && ! grep -qE "^${PROXY_IP}[[:space:]]+google-mcp-proxy(\$|[[:space:]])" /etc/hosts 2>/dev/null; then
      printf '%s google-mcp-proxy\n' "${PROXY_IP}" >>/etc/hosts 2>/dev/null || true
    fi
    ip route replace 169.254.169.254/32 via "${META_IP}" 2>/dev/null || true
    expected_proj="${GOOGLE_CLOUD_PROJECT:-${GCLOUD_PROJECT:-}}"
    if curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
      "http://${META_IP}/computeMetadata/v1/project/project-id" >/dev/null 2>&1 &&
      got_proj="$(curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
        http://169.254.169.254/computeMetadata/v1/project/project-id 2>/dev/null)" &&
      { [ -z "${expected_proj}" ] || [ "${got_proj}" = "${expected_proj}" ]; } &&
      curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
        http://metadata.google.internal/computeMetadata/v1/project/numeric-project-id >/dev/null 2>&1; then
      rm -f /root/.config/gcloud/gce /home/judge/.config/gcloud/gce 2>/dev/null || true
      exit 0
    fi
    if curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
      "http://${META_IP}/computeMetadata/v1/project/project-id" >/dev/null 2>&1; then
      blocked_route=$((blocked_route + 1))
      if [ "${blocked_route}" -eq 2 ]; then
        start_loopback_forwarder "${META_IP}"
      elif [ "${blocked_route}" -ge 6 ]; then
        echo "ERROR: metadata sidecar is responding at ${META_IP}, but 169.254.169.254/32 traffic is blocked on the bridge." >&2
        exit 1
      fi
    fi
  else
    ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
    missing_dns=$((missing_dns + 1))
    if [ "${missing_dns}" -ge 20 ]; then
      echo "ERROR: metadata sidecar is not running (DNS resolution for 'metadata' failed)." >&2
      dump_metadata_error
      exit 1
    fi
  fi
  sleep 0.5
done

echo "ERROR: timed out waiting for metadata sidecar to respond." >&2
dump_metadata_error
exit 1
