#!/usr/bin/env bash
# Parent runner owns the VM, test CA and encrypted repository. Never reboot the parent.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
[[ ${AIDEVOPS_DISPOSABLE_HOST:-} == 1 && $EUID -ne 0 && -w /dev/kvm ]]
umask 077
source_dir=$PWD
scratch=$(mktemp -d)
jail=$(sudo mktemp -d /var/lib/aidevops-sftp-XXXXXXXX)
cleanup() {
  if [[ -n ${vm_pid:-} ]]; then
    kill "$vm_pid" 2>/dev/null || true
    wait "$vm_pid" || true
  fi
  if sudo test -s "$scratch/sshd.pid"; then
    sudo kill "$(sudo cat "$scratch/sshd.pid")" || true
  fi
  sudo rm -rf -- "$scratch" "$jail"
}
trap cleanup EXIT
cd "$scratch"

echo "Verify Ubuntu 24.04 cloud image"
image=noble-server-cloudimg-amd64.img
for file in SHA256SUMS SHA256SUMS.gpg "$image"; do
  curl --fail --silent --show-error --location --retry 3 -O "https://cloud-images.ubuntu.com/noble/current/$file"
done
gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS
grep -E ' [ *]noble-server-cloudimg-amd64\.img$' SHA256SUMS | sha256sum --check -
qemu-img resize -f qcow2 "$image" 16G

for key in guest-host guest-client archive-host archive-client; do
  ssh-keygen -q -t ed25519 -N "" -f "$key"
done
printf '[127.0.0.1]:2224 %s\n' "$(cat guest-host.pub)" > guest-known
printf '[10.0.2.2]:2225 %s\n' "$(cat archive-host.pub)" > archive-known
openssl rand -hex 32 > lab-restic-password
sudo chmod 755 "$jail"
sudo install -m 644 archive-client.pub "$jail/authorized_keys"
sudo install -d -m 700 -o "$(id -un)" "$jail/repo"
sudo install -d -m 755 /run/sshd
cat > sshd_config <<CONFIG
ListenAddress 127.0.0.1
Port 2225
HostKey $scratch/archive-host
PidFile $scratch/sshd.pid
UsePAM yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthenticationMethods publickey
AuthorizedKeysFile $jail/authorized_keys
AllowUsers $(id -un)
DisableForwarding yes
ChrootDirectory $jail
ForceCommand internal-sftp -d /repo
Subsystem sftp internal-sftp
CONFIG
sudo /usr/sbin/sshd -f "$scratch/sshd_config"
cat > config <<CONFIG
Host ad-backup
  HostName 10.0.2.2
  User $(id -un)
  Port 2225
  IdentityFile /root/.ssh/archive-client
  IdentitiesOnly yes
  UserKnownHostsFile /root/.ssh/archive-known
  StrictHostKeyChecking yes
  BatchMode yes
CONFIG

echo "Boot disposable KVM guest with pinned SSH identity"
printf 'instance-id: aidevops-recovery-ci\nlocal-hostname: recovery-guest\n' > meta-data
python3 - <<'PY' > user-data
import json
from pathlib import Path
print("#cloud-config")
print(json.dumps({
    "ssh_pwauth": False,
    "ssh_authorized_keys": [Path("guest-client.pub").read_text().strip()],
    "ssh_keys": {
        "ed25519_private": Path("guest-host").read_text(),
        "ed25519_public": Path("guest-host.pub").read_text().strip(),
    },
}))
PY
cloud-localds seed.img user-data meta-data
qemu-system-x86_64 -accel kvm -cpu host -m 4096 -smp 3 -display none -serial file:console.log \
  -drive "file=$image,format=qcow2,if=virtio" -drive file=seed.img,format=raw,if=virtio,readonly=on \
  -netdev user,id=guest,hostfwd=tcp:127.0.0.1:2224-:22 -device virtio-net-pci,netdev=guest &
vm_pid=$!
guest=(ssh -T -p 2224 -i guest-client -o "UserKnownHostsFile=$scratch/guest-known"
  -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3 ubuntu@127.0.0.1)
wait_boot() {
  for _ in {1..65}; do
    kill -0 "$vm_pid"
    if boot_id=$("${guest[@]}" cat /proc/sys/kernel/random/boot_id 2>ssh-errors) &&
       [[ $boot_id =~ ^[a-f0-9-]{36}$ && $boot_id != "${1:-}" ]]; then
      local status=0
      "${guest[@]}" sudo cloud-init status --wait --format json > cloud-status || status=$?
      # Exit 2 includes non-fatal warnings. Report them and independently
      # require the boot, pinned SSH identity and provisioning prerequisites.
      [[ $status == 0 || $status == 2 ]] || return "$status"
      jq -e 'select(.status == "done" and (.errors | length) == 0 and
          ((.recoverable_errors // {} | keys) - ["WARNING"] | length) == 0)
        | {status, extended_status, warning_counts: (.recoverable_errors // {} | map_values(length))}' cloud-status
      if [[ $status == 2 ]]; then
        echo "::warning::cloud-init reported recoverable issues. Checking the guest separately."
      fi
      "${guest[@]}" 'test "$(hostname)" = recovery-guest && sudo -n true'
      return
    fi
    sleep 3
  done
  tail -n 3 ssh-errors
  echo "Guest boot timed out"
  exit 1
}
wait_boot
tar -cf - archive-client archive-known config | "${guest[@]}" 'sudo install -d -m 700 /root/.ssh && sudo tar -xf - --no-same-owner -C /root/.ssh'
"${guest[@]}" 'sudo tee /root/lab-restic-password >/dev/null && sudo chmod 600 /root/lab-restic-password' < lab-restic-password
echo "Check pinned, chrooted SFTP access from the guest"
"${guest[@]}" 'sudo sftp -b - ad-backup' <<< 'ls /repo/'
git -C "$source_dir" archive HEAD | "${guest[@]}" 'mkdir app && tar -xf - -C app'
echo "Provision isolated Docker, database, and TLS fixture"
"${guest[@]}" 'cd app && sudo bash -se' < "$source_dir/tests/integration/provision_guest.sh"

# From the parent, validate both TLS trust and hostname through a TCP-only SSH tunnel.
"${guest[@]}" 'sudo cat /usr/local/share/ca-certificates/aidevops-lab.crt' > lab.crt
check_https() {
  ssh -fNT -M -S "$scratch/tunnel" -o ExitOnForwardFailure=yes -L 127.0.0.1:18443:127.0.0.1:28089 "${guest[@]:1}"
  curl -fsS --max-time 10 --noproxy '*' --cacert lab.crt --resolve web.example.test:18443:127.0.0.1 \
    https://web.example.test:18443/health | jq -e --arg v "$1" '.version == $v' >/dev/null
  ssh -S "$scratch/tunnel" -O exit ubuntu@127.0.0.1
  echo "Parent HTTPS probe verified expected version $1"
}
check_https v1
repositories=("$jail"/repo/*/config)
[[ ${#repositories[@]} == 1 && -s ${repositories[0]} ]]
restic --repo "${repositories[0]%/config}" --password-file lab-restic-password --no-cache check --read-data
echo "Independent repository read passed on the parent"

phase='cd app && sudo env AIDEVOPS_DISPOSABLE_HOST=1 /opt/aidevops/venv/bin/python tests/integration/reboot_lab.py'
"${guest[@]}" "$phase start"
# Issue the reboot only via the pinned guest connection and check its boot ID independently.
"${guest[@]}" 'sudo systemd-run --on-active=2s /usr/bin/systemctl reboot'
wait_boot "$boot_id"
"${guest[@]}" "sudo systemctl is-active aidevops.service && $phase finish"
check_https reboot-candidate
