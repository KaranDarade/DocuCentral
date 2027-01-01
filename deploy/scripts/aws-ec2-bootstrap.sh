#!/usr/bin/env bash
set -euo pipefail

# DocuCentral AWS Staging EC2 Bootstrap (Ubuntu Server 24.04 LTS, x86_64).
# Run as root via AWS Systems Manager Session Manager (zero SSH).
# Idempotent: safe to re-run without flushing DOCKER-USER or locking out SSM.
#
# Optional environment overrides (strictly validated before generating firewall rules):
#   AWS_DOCKER_APP_SUBNET (default: 10.250.0.0/24)
#   AWS_BACKEND_IP        (default: 10.250.0.11)
#   AWS_BACKEND_EDGE_IP   (default: 172.30.0.3)
#   AWS_WORKER_IP         (default: 10.250.0.12)

APP_SUBNET="${AWS_DOCKER_APP_SUBNET:-10.250.0.0/24}"
EDGE_SUBNET="172.30.0.0/28"
PROXY_EDGE_IP="172.30.0.2"
BACKEND_APP_IP="${AWS_BACKEND_IP:-10.250.0.11}"
BACKEND_EDGE_IP="${AWS_BACKEND_EDGE_IP:-172.30.0.3}"
WORKER_APP_IP="${AWS_WORKER_IP:-10.250.0.12}"

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Run aws-ec2-bootstrap.sh as root (e.g. sudo bash deploy/scripts/aws-ec2-bootstrap.sh)." >&2
  exit 1
fi

echo "[1/6] Checking OS package prerequisites..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg python3 iptables

echo "[2/6] Validating Docker subnets, container IP overrides, and VPC/host-route overlap..."
python3 - "$APP_SUBNET" "$EDGE_SUBNET" "$PROXY_EDGE_IP" "$BACKEND_APP_IP" "$BACKEND_EDGE_IP" "$WORKER_APP_IP" <<'PYEOF'
import ipaddress
import subprocess
import sys
import urllib.request

app_net = ipaddress.ip_network(sys.argv[1], strict=True)
edge_net = ipaddress.ip_network(sys.argv[2], strict=True)
proxy_edge_ip = ipaddress.ip_address(sys.argv[3])
backend_app_ip = ipaddress.ip_address(sys.argv[4])
backend_edge_ip = ipaddress.ip_address(sys.argv[5])
worker_app_ip = ipaddress.ip_address(sys.argv[6])

if not isinstance(app_net, ipaddress.IPv4Network) or not isinstance(edge_net, ipaddress.IPv4Network):
    raise SystemExit("ERROR: APP_SUBNET and EDGE_SUBNET must be strict IPv4 CIDRs.")
for label, ip_obj, expected_net in (
    ("AWS_BACKEND_IP", backend_app_ip, app_net),
    ("AWS_WORKER_IP", worker_app_ip, app_net),
    ("AWS_BACKEND_EDGE_IP", backend_edge_ip, edge_net),
):
    if not isinstance(ip_obj, ipaddress.IPv4Address):
        raise SystemExit(f"ERROR: {label} must be a valid IPv4 address (got {ip_obj!r}).")
    if ip_obj not in expected_net:
        raise SystemExit(f"ERROR: {label} ({ip_obj}) is outside expected subnet {expected_net}.")
    if ip_obj == expected_net.network_address or ip_obj == expected_net.broadcast_address:
        raise SystemExit(f"ERROR: {label} ({ip_obj}) cannot be network or broadcast address.")

if backend_app_ip == worker_app_ip:
    raise SystemExit("ERROR: AWS_BACKEND_IP and AWS_WORKER_IP must be distinct.")
if backend_edge_ip == proxy_edge_ip:
    raise SystemExit(f"ERROR: AWS_BACKEND_EDGE_IP cannot collide with Caddy proxy IP {proxy_edge_ip}.")

if app_net.overlaps(edge_net):
    raise SystemExit(f"ERROR: app subnet {app_net} overlaps edge_proxy subnet {edge_net}.")

for label, net_str in [("loopback", "127.0.0.0/8"), ("link-local/IMDS", "169.254.0.0/16")]:
    bad = ipaddress.ip_network(net_str)
    if app_net.overlaps(bad) or edge_net.overlaps(bad):
        raise SystemExit(f"ERROR: Docker subnet overlaps {label} ({bad}).")

forbidden = []

# Fetch live VPC & subnet CIDRs via IMDSv2
try:
    tok_req = urllib.request.Request(
        "http://169.254.169.254/latest/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    )
    with urllib.request.urlopen(tok_req, timeout=3) as resp:
        token = resp.read().decode("utf-8").strip()

    def imds_get(path: str) -> str:
        req = urllib.request.Request(
            f"http://169.254.169.254/latest/meta-data/{path}",
            headers={"X-aws-ec2-metadata-token": token},
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.read().decode("utf-8").strip()

    macs = [m.strip() for m in imds_get("network/interfaces/macs/").splitlines() if m.strip()]
    for mac in macs:
        for field in ("vpc-ipv4-cidr-blocks", "subnet-ipv4-cidr-block"):
            try:
                raw = imds_get(f"network/interfaces/macs/{mac}{field}")
            except Exception:
                continue
            for line in raw.splitlines():
                line = line.strip()
                if line:
                    forbidden.append((f"IMDS {field}", ipaddress.ip_network(line, strict=False)))
except Exception as exc:
    raise SystemExit(f"ERROR: Unable to query IMDSv2 network metadata: {exc}")

# Check host kernel IPv4 routes
route_proc = subprocess.run(["ip", "-4", "route", "show"], capture_output=True, text=True, check=True)
for line in route_proc.stdout.splitlines():
    token = line.strip().split(" ", 1)[0]
    if token in {"", "default"}:
        continue
    try:
        route_net = ipaddress.ip_network(token, strict=False)
        if route_net == app_net or route_net == edge_net:
            continue
        forbidden.append((f"host route {token}", route_net))
    except ValueError:
        continue

for label, net in forbidden:
    if app_net.overlaps(net):
        raise SystemExit(f"ERROR: app subnet {app_net} overlaps {label} ({net}).")
    if edge_net.overlaps(net):
        raise SystemExit(f"ERROR: edge_proxy subnet {edge_net} overlaps {label} ({net}).")

print(
    f"Validation passed: app={app_net}, edge_proxy={edge_net}, "
    f"backend=({backend_app_ip}, {backend_edge_ip}), worker={worker_app_ip}, checked={len(forbidden)} ranges."
)
PYEOF

echo "[3/6] Ensuring Docker Engine and Compose plugin (>= v2.24.4) independently + AWS CLI..."
ensure_docker_repo() {
  if [ ! -f /etc/apt/sources.list.d/docker.list ]; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
  fi
}

if ! command -v docker >/dev/null 2>&1; then
  ensure_docker_repo
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

# Check Docker Compose plugin independently even when Docker Engine was already installed
compose_ok() {
  local raw
  if ! raw="$(docker compose version --short 2>/dev/null)"; then
    return 1
  fi
  raw="${raw#v}"
  python3 - "$raw" <<'PYEOF'
import sys
parts = [int(x) for x in sys.argv[1].split("-")[0].split(".")[:3]]
while len(parts) < 3:
    parts.append(0)
raise SystemExit(0 if tuple(parts) >= (2, 24, 4) else 1)
PYEOF
}

if ! compose_ok; then
  echo "Docker Compose plugin missing or < 2.24.4; installing/upgrading docker-compose-plugin..."
  ensure_docker_repo
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends docker-compose-plugin
fi
if ! compose_ok; then
  echo "ERROR: Docker Compose >= 2.24.4 is required for '!reset' support." >&2
  exit 1
fi
echo "Docker Compose verified: $(docker compose version --short)"

if ! command -v aws >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends unzip
  TMP_CLI="$(mktemp -d)"
  trap 'rm -rf "$TMP_CLI"' EXIT
  curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "${TMP_CLI}/awscliv2.zip"
  unzip -q "${TMP_CLI}/awscliv2.zip" -d "$TMP_CLI"
  "${TMP_CLI}/aws/install" --update
  rm -rf "$TMP_CLI"
  trap - EXIT
fi

echo "[4/6] Configuring 2 GB swap safety file..."
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
fi
if ! swapon --show=NAME | grep -qx "/swapfile"; then
  swapon /swapfile
fi
if ! grep -q "^/swapfile " /etc/fstab; then
  echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi
echo "vm.swappiness=10" > /etc/sysctl.d/99-docucentral-swap.conf
sysctl -q -p /etc/sysctl.d/99-docucentral-swap.conf

echo "[5/6] Installing persistent IMDSv2 firewall isolation (IPv4 + IPv6, zero ESTABLISHED bypass)..."
cat > /usr/local/sbin/docucentral-imds-firewall.sh <<EOF
#!/usr/bin/env bash
set -euo pipefail

BACKEND_APP_IP="${BACKEND_APP_IP}"
BACKEND_EDGE_IP="${BACKEND_EDGE_IP}"
WORKER_APP_IP="${WORKER_APP_IP}"

# Wait briefly for Docker to create DOCKER-USER chain after daemon start/restart
for _ in \$(seq 1 15); do
  if iptables -L DOCKER-USER -n >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
iptables -L DOCKER-USER -n >/dev/null 2>&1

# Dedicated alternating chains swap atomically with ZERO temporary fail-open window
# and without ever flushing Docker's own DOCKER-USER rules.
# IMPORTANT: No ESTABLISHED,RELATED RETURN rule precedes IMDS checks.
if iptables -C DOCKER-USER -j DOCUCENTRAL-IMDS-A 2>/dev/null; then
  OLD_V4="DOCUCENTRAL-IMDS-A"
  NEW_V4="DOCUCENTRAL-IMDS-B"
else
  OLD_V4="DOCUCENTRAL-IMDS-B"
  NEW_V4="DOCUCENTRAL-IMDS-A"
fi
iptables -N "\${NEW_V4}" 2>/dev/null || true
iptables -F "\${NEW_V4}"
iptables -A "\${NEW_V4}" -s "\${BACKEND_APP_IP}/32" -d 169.254.169.254/32 -j RETURN
iptables -A "\${NEW_V4}" -s "\${BACKEND_EDGE_IP}/32" -d 169.254.169.254/32 -j RETURN
iptables -A "\${NEW_V4}" -s "\${WORKER_APP_IP}/32" -d 169.254.169.254/32 -j RETURN
iptables -A "\${NEW_V4}" -d 169.254.169.254/32 -j DROP

# Remove duplicate jumps to target chain at positions > 1 (reverse order keeps indices stable
# and never removes the live rule at position 1).
dedupe_jump() {
  local cmd="\$1"
  local chain="\$2"
  local nums
  nums="\$("\$cmd" -L DOCKER-USER --line-numbers -n | awk -v target="\$chain" '\$1 ~ /^[0-9]+\$/ && \$1 > 1 && \$2 == target { print \$1 }' | sort -rn)"
  for num in \$nums; do
    "\$cmd" -D DOCKER-USER "\$num"
  done
}

# Activate fully populated NEW_V4 at position 1 BEFORE unlinking OLD_V4 (zero gap)
iptables -I DOCKER-USER 1 -j "\${NEW_V4}"
dedupe_jump iptables "\${NEW_V4}"
while iptables -C DOCKER-USER -j "\${OLD_V4}" 2>/dev/null; do
  iptables -D DOCKER-USER -j "\${OLD_V4}"
done
while iptables -C DOCKER-USER -j DOCUCENTRAL-IMDS 2>/dev/null; do
  iptables -D DOCKER-USER -j DOCUCENTRAL-IMDS
done
iptables -F "\${OLD_V4}" 2>/dev/null || true
iptables -X "\${OLD_V4}" 2>/dev/null || true
iptables -F DOCUCENTRAL-IMDS 2>/dev/null || true
iptables -X DOCUCENTRAL-IMDS 2>/dev/null || true

# IPv6 IMDS (fd00:ec2::254): atomic A/B chain swap when ip6tables DOCKER-USER exists.
# If unavailable, verify Docker IPv6 container networking is explicitly disabled; else fail closed.
if command -v ip6tables >/dev/null 2>&1 && ip6tables -L DOCKER-USER -n >/dev/null 2>&1; then
  if ip6tables -C DOCKER-USER -j DOCUCENTRAL-IMDS6-A 2>/dev/null; then
    OLD_V6="DOCUCENTRAL-IMDS6-A"
    NEW_V6="DOCUCENTRAL-IMDS6-B"
  else
    OLD_V6="DOCUCENTRAL-IMDS6-B"
    NEW_V6="DOCUCENTRAL-IMDS6-A"
  fi
  ip6tables -N "\${NEW_V6}" 2>/dev/null || true
  ip6tables -F "\${NEW_V6}"
  ip6tables -A "\${NEW_V6}" -d fd00:ec2::254/128 -j DROP
  ip6tables -I DOCKER-USER 1 -j "\${NEW_V6}"
  dedupe_jump ip6tables "\${NEW_V6}"
  while ip6tables -C DOCKER-USER -j "\${OLD_V6}" 2>/dev/null; do
    ip6tables -D DOCKER-USER -j "\${OLD_V6}"
  done
  while ip6tables -C DOCKER-USER -j DOCUCENTRAL-IMDS6 2>/dev/null; do
    ip6tables -D DOCKER-USER -j DOCUCENTRAL-IMDS6
  done
  ip6tables -F "\${OLD_V6}" 2>/dev/null || true
  ip6tables -X "\${OLD_V6}" 2>/dev/null || true
  ip6tables -F DOCUCENTRAL-IMDS6 2>/dev/null || true
  ip6tables -X DOCUCENTRAL-IMDS6 2>/dev/null || true
else
  python3 - <<'PYEOF'
import json, os, subprocess, sys
daemon_cfg = "/etc/docker/daemon.json"
if os.path.exists(daemon_cfg):
    with open(daemon_cfg, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("ipv6") is True:
        raise SystemExit("ERROR: Docker IPv6 is enabled in /etc/docker/daemon.json, but ip6tables DOCKER-USER is unavailable.")
proc = subprocess.run(["docker", "network", "ls", "-q"], capture_output=True, text=True, check=False)
if proc.returncode == 0:
    ids = [x.strip() for x in proc.stdout.splitlines() if x.strip()]
    if ids:
        insp = subprocess.run(["docker", "network", "inspect", *ids], capture_output=True, text=True, check=True)
        for net in json.loads(insp.stdout):
            if net.get("EnableIPv6") is True:
                raise SystemExit(
                    f"ERROR: Docker network '{net.get('Name')}' has EnableIPv6=true, "
                    "but ip6tables DOCKER-USER is unavailable to block fd00:ec2::254."
                )
print("Verified: Docker IPv6 container networking is disabled (no ip6tables DOCKER-USER present).")
PYEOF
fi
EOF
chmod 750 /usr/local/sbin/docucentral-imds-firewall.sh

cat > /etc/systemd/system/docucentral-imds-firewall.service <<'EOF'
[Unit]
Description=DocuCentral IMDSv2 container isolation firewall (IPv4 + IPv6)
After=docker.service network-online.target
Wants=network-online.target
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/docucentral-imds-firewall.sh

[Install]
WantedBy=multi-user.target docker.service
EOF

systemctl daemon-reload
systemctl enable --now docucentral-imds-firewall.service

echo "[6/6] Installing DuckDNS boot-time IPv4 sync service..."
mkdir -p /etc/docucentral
chmod 700 /etc/docucentral
if [ ! -f /etc/docucentral/duckdns.env ]; then
  cat > /etc/docucentral/duckdns.env <<'EOF'
DUCKDNS_SUBDOMAIN=
DUCKDNS_TOKEN=
EOF
  chmod 600 /etc/docucentral/duckdns.env
fi

cat > /usr/local/sbin/docucentral-duckdns-sync.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

# Reads /etc/docucentral/duckdns.env safely via Python (NO `source`, NO secret logging).
exec python3 - <<'PYEOF'
import urllib.parse
import urllib.request

env_path = "/etc/docucentral/duckdns.env"
values = {}
with open(env_path, "r", encoding="utf-8") as fh:
    for line in fh:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")

subdomain = values.get("DUCKDNS_SUBDOMAIN", "")
token = values.get("DUCKDNS_TOKEN", "")
if not subdomain or not token:
    print("DuckDNS sync skipped: /etc/docucentral/duckdns.env not yet populated.")
    raise SystemExit(0)

query = urllib.parse.urlencode({"domains": subdomain, "token": token, "ip": ""})
url = f"https://www.duckdns.org/update?{query}"
with urllib.request.urlopen(url, timeout=15) as resp:
    body = resp.read(64).decode("utf-8", errors="replace").strip()
if body == "OK":
    print(f"DuckDNS update OK for subdomain '{subdomain}'.")
    raise SystemExit(0)
raise SystemExit(f"ERROR: DuckDNS update returned '{body}' for subdomain '{subdomain}'.")
PYEOF
EOF
chmod 750 /usr/local/sbin/docucentral-duckdns-sync.sh

cat > /etc/systemd/system/docucentral-duckdns.service <<'EOF'
[Unit]
Description=DocuCentral DuckDNS public IPv4 sync on boot
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/docucentral-duckdns-sync.sh

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable docucentral-duckdns.service

echo "Bootstrap complete. Populate /etc/docucentral/duckdns.env (chmod 600) and run: systemctl start docucentral-duckdns.service"
