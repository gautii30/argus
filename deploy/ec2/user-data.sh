#!/bin/bash
# cloud-init user data for the ARGUS staging instance (Amazon Linux 2023, arm64).
# Installs Docker and a checksum-pinned Docker Compose plugin, creates /opt/argus, and installs a
# boot-time firewall rule so that only the api and worker containers can reach the EC2 instance
# metadata service. Contains no secrets; instance secrets are generated later on the instance.
set -euo pipefail

dnf install -y docker
systemctl enable --now docker

COMPOSE_VERSION=v2.32.4
COMPOSE_SHA256=0c4591cf3b1ed039adcd803dbbeddf757375fc08c11245b0154135f838495a2f
install -d -m 0755 /usr/local/lib/docker/cli-plugins
curl -fsSL -o /tmp/docker-compose \
  "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-aarch64"
echo "${COMPOSE_SHA256}  /tmp/docker-compose" | sha256sum -c -
install -m 0755 /tmp/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
rm -f /tmp/docker-compose

# Only api (10.250.0.10) and worker (10.250.0.11) may use the instance role. Every other container
# (web, postgres, one-off runs, any other docker network) is dropped before it reaches IMDS.
cat > /usr/local/sbin/argus-imds-firewall <<'EOF'
#!/bin/bash
set -euo pipefail
iptables -N DOCKER-USER 2>/dev/null || true
rule=(-d 169.254.169.254/32 ! -s 10.250.0.10/31 -j DROP)
iptables -C DOCKER-USER "${rule[@]}" 2>/dev/null || iptables -I DOCKER-USER 1 "${rule[@]}"
EOF
chmod 0755 /usr/local/sbin/argus-imds-firewall
cat > /etc/systemd/system/argus-imds-firewall.service <<'EOF'
[Unit]
Description=Restrict container access to EC2 instance metadata (ARGUS)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/argus-imds-firewall
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now argus-imds-firewall.service

# 1 GiB swap as headroom for image loads; the measured stack uses ~0.4 GiB.
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=1024
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

install -d -m 0750 -o root -g root /opt/argus /opt/argus/runs /opt/argus/backups
echo "argus user-data complete" > /var/log/argus-user-data.done
