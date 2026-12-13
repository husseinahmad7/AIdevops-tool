#!/usr/bin/env bash
# The preceding Docker suite leaves its disposable fixture for these four tests.
# Never install accounts, enable units or change system files on a developer host.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
[[ ${AIDEVOPS_DISPOSABLE_HOST:-} == 1 && $EUID -ne 0 ]]
sudo test -s /var/lib/aidevops/state.sqlite
[[ ! -e /etc/aidevops && ! -e /opt/aidevops ]]
for principal in operator agent; do
  if id "ado-$principal" &>/dev/null; then exit 1; fi
done

umask 077
scratch=$(mktemp -d)
cleanup() {
  if [[ -s "$scratch/sshd.pid" ]]; then
    sudo kill "$(cat "$scratch/sshd.pid")" || true
  fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT
report="$RUNNER_TEMP/aidevops-report.json"
policy=$(sudo jq -er 'select(.root == "/var/lib/aidevops") | .policy' "$report")
host_id=$(sudo jq -er '.host_id' "$policy")
host=/opt/aidevops/venv/bin/aidevops-host
sudo "$(command -v python)" -m venv /opt/aidevops/venv
sudo /opt/aidevops/venv/bin/pip install .
sudo "$host" install --policy "$policy"

# Trust the public key generated here. Never learn a host key from the network.
ssh-keygen -q -t ed25519 -N "" -f "$scratch/host"
printf '[127.0.0.1]:2222 %s\n' "$(cat "$scratch/host.pub")" > "$scratch/known_hosts"
for principal in operator agent; do
  ssh-keygen -q -t ed25519 -N "" -f "$scratch/$principal"
  sudo "$host" enroll "$principal" --public-key "$scratch/$principal.pub"
done
jq -n --arg dir "$scratch" --arg id "$host_id" '
  def target($name): {host:"127.0.0.1",port:2222,user:("ado-"+$name),
      host_id:$id,identity:($dir+"/"+$name),known_hosts:($dir+"/known_hosts")};
  {targets:{agent:target("agent"),operator:target("operator")}}
' > "$scratch/targets.json"

cat > "$scratch/sshd_config" <<CONFIG
ListenAddress 127.0.0.1
Port 2222
HostKey $scratch/host
PidFile $scratch/sshd.pid
UsePAM yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthenticationMethods publickey
AllowUsers ado-operator ado-agent
DisableForwarding yes
PermitTTY no
CONFIG
sudo mkdir -p /run/sshd
sudo /usr/sbin/sshd -t -f "$scratch/sshd_config"
sudo /usr/sbin/sshd -f "$scratch/sshd_config"
for attempt in {1..30}; do
  if sudo test -S /var/lib/aidevops/control.sock; then break; fi
  sleep 1
done
sudo test -S /var/lib/aidevops/control.sock
AIDEVOPS_SSH_TEST_TARGETS="$scratch/targets.json" \
  .venv/bin/python -m pytest tests/integration/test_ssh_protocol.py -q
