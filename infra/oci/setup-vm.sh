#!/usr/bin/env bash
set -euo pipefail

DOMAIN="${1:-}"
export DEBIAN_FRONTEND=noninteractive

echo "[oci-setup] Bootstrapping TRACE on Oracle Cloud Ubuntu VM..."

# 1. Add 1 GB swap (safety net on 1 GB AMD E2.1.Micro; harmless on Ampere A1)
if [[ ! -f /swapfile ]] && [[ "$(free -m | awk '/^Mem:/{print $2}')" -lt 3000 ]]; then
  fallocate -l 1G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 2. Install Docker, Caddy, curl, and iptables-persistent
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg debian-keyring debian-archive-keyring apt-transport-https iptables-persistent

if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker
usermod -aG docker "${SUDO_USER:-ubuntu}" || true

if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg --yes
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  apt-get update -qq
  apt-get install -y -qq caddy
fi

# 3. Open ports 80 and 443 in OCI Ubuntu's default iptables firewall (common OCI gotcha!)
iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
netfilter-persistent save >/dev/null 2>&1 || true

# 4. Resolve public IP -> free automatic HTTPS domain via sslip.io if no custom domain supplied
if [[ -z "${DOMAIN}" ]]; then
  PUBLIC_IP="$(curl -4 -fsS https://ifconfig.me)"
  DOMAIN="${PUBLIC_IP//./-}.sslip.io"
fi
echo "[oci-setup] Configuring Caddy automatic Let's Encrypt HTTPS for: https://${DOMAIN}"

mkdir -p /etc/trace /etc/caddy /opt/trace
chmod 700 /etc/trace

cat > /etc/caddy/trace-upstream.caddy <<'EOF'
reverse_proxy 127.0.0.1:8081 {
    flush_interval -1
    transport http {
        read_timeout 300s
        write_timeout 300s
    }
}
EOF

cat > /etc/caddy/Caddyfile <<EOF
{
    admin off
}

${DOMAIN} {
    request_body {
        max_size 26MB
    }
    import /etc/caddy/trace-upstream.caddy
}
EOF

caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl enable --now caddy
systemctl reload caddy

echo "[oci-setup] Done! HTTPS endpoint will be: https://${DOMAIN}"
