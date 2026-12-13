#!/usr/bin/env bash
# Sent via the parent's pinned SSH connection to the fresh guest only.
set -euo pipefail
[[ $EUID -eq 0 && -s /root/lab-restic-password && ! -e /var/lib/aidevops ]]
[[ $(hostname) == recovery-guest && $(systemd-detect-virt) == kvm ]]
export DEBIAN_FRONTEND=noninteractive
apt-get -qq update
apt-get -qq install -y docker.io docker-compose-v2 podman restic python3-venv jq openssl
systemctl enable --now docker
python3 -m venv /opt/aidevops/venv
/opt/aidevops/venv/bin/pip install -q '.[dev,mcp]'
printf '127.0.0.1 web.example.test api.example.test\n' >> /etc/hosts

umask 077
mkdir /root/test-tls
(
  cd /root/test-tls
  ca=/usr/local/share/ca-certificates/aidevops-lab.crt
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -keyout ca.key -out "$ca" -days 2 -subj /CN=AIdevops-Lab-CA -addext 'basicConstraints=critical,CA:TRUE'
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -keyout privkey.pem -out request.csr -subj /CN=web.example.test
  printf 'subjectAltName=DNS:web.example.test,DNS:api.example.test\nextendedKeyUsage=serverAuth\n' > extensions
  openssl x509 -req -in request.csr -CA "$ca" -CAkey ca.key -CAcreateserial \
    -days 2 -extfile extensions -out fullchain.pem
  chmod 644 "$ca"
  update-ca-certificates
)
AIDEVOPS_DISPOSABLE_HOST=1 AIDEVOPS_KEEP_FIXTURE=1 AIDEVOPS_TEST_SFTP=1 \
  AIDEVOPS_TEST_CERTS=/root/test-tls AIDEVOPS_TEST_HOST_ROOT=/var/lib/aidevops \
  AIDEVOPS_INTEGRATION_REPORT=/root/fixture.json /opt/aidevops/venv/bin/python -m pytest -q \
  tests/integration/test_docker_runtime.py::test_rehearsal_leaves_live_storage_and_writes_intact
/opt/aidevops/venv/bin/aidevops-host install --policy "$(jq -er .policy /root/fixture.json)"
