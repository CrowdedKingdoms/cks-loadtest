#!/bin/bash
# prewarm.sh java|build <ip>: what mesh.py up / gen-install would install first, done ahead so the start is not held by apt.
set -u
kind=$1; ip=$2
pre='sudo mkdir -p /etc/needrestart/conf.d; echo "\$nrconf{restart} = '"'"'l'"'"'; \$nrconf{kernelhints} = 0;" | sudo tee /etc/needrestart/conf.d/90-mesh.conf >/dev/null; sudo systemctl disable --now apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true; cloud-init status --wait >/dev/null 2>&1 || true;'
if [ "$kind" = java ]; then
  cmd="$pre"' if ! command -v java >/dev/null 2>&1; then sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=900 update -qq >/tmp/apt-java.log 2>&1; sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=900 install -y -qq openjdk-25-jre-headless >>/tmp/apt-java.log 2>&1; fi; java -version 2>&1 | head -1'
else
  cmd="$pre"' if ! command -v cmake >/dev/null 2>&1 || ! command -v g++ >/dev/null 2>&1; then sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=900 update -qq >/tmp/apt-build.log 2>&1; sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=900 install -y -qq cmake g++ make libssl-dev zlib1g-dev >>/tmp/apt-build.log 2>&1; fi; cmake --version | head -1'
fi
echo "$ip $(date -u +%T) $(tailscale ssh ubuntu@$ip "$cmd" 2>&1 | tail -1)"
