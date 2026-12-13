#!/usr/bin/env bash
# Read-only acceptance of this project's GitHub Pages publication.
set -euo pipefail
domain=husseinahmad7.github.io
url="https://$domain/AIdevops-tool/"
mapfile -t ipv4 < <(dig +timeout=6 +tries=2 +short "$domain." A | sort -u)
mapfile -t ipv6 < <(dig +timeout=6 +tries=2 +short "$domain." AAAA | sort -u)
printf 'A %s\n' "${ipv4[@]}"
printf 'AAAA %s\n' "${ipv6[@]}"
[[ ${#ipv4[@]} -gt 0 && ${#ipv6[@]} -gt 0 ]]
python3 - "${ipv4[@]}" "${ipv6[@]}" <<'PY'
import ipaddress
import sys
ips = [ipaddress.ip_address(item) for item in sys.argv[1:]]
if {ip.version for ip in ips} != {4, 6} or not all(ip.is_global for ip in ips):
    raise SystemExit("Expected public IPv4 and IPv6 DNS records")
PY
verify_address() {
  local ip=$1
  [[ $ip != *:* ]] || ip="[$ip]"
  curl -fsS --proto '=https' --noproxy '*' --connect-timeout 7 --max-time 15 \
    --resolve "$domain:443:$ip" "$url" | cmp - site/index.html
  echo "Verified trusted HTTPS and exact published HTML via $ip"
}
for address in "${ipv4[@]}"; do verify_address "$address"; done
if ip -6 route get "${ipv6[0]}" >/dev/null 2>&1; then
  for address in "${ipv6[@]}"; do verify_address "$address"; done
else
  echo "No IPv6 route from this client. AAAA records observed, IPv6 HTTP not tested here."
fi
openssl s_client -connect "${ipv4[0]}:443" -servername "$domain" \
  -verify_return_error -verify_hostname "$domain" </dev/null 2>/dev/null |
  openssl x509 -noout -issuer -subject -dates -fingerprint -sha256 -checkend 0
