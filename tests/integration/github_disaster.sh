#!/usr/bin/env bash
# Run only in the manual, two-job GitHub-hosted lab. No customer inputs.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
[[ ${AIDEVOPS_DISPOSABLE_HOST:-} == 1 && $EUID -ne 0 ]]
[[ ! -e /var/lib/aidevops && ! -e /var/lib/aidevops-fixture ]]
[[ ${DR_PASSWORD:-} =~ ^[0-9a-f]{64}$ ]] || { echo "Missing disposable lab key"; exit 1; }
umask 077
lab=/var/lib/aidevops-fixture
sudo install -d -m 700 "$lab"
printf '%s' "$DR_PASSWORD" | sudo tee "$lab/password" >/dev/null
unset DR_PASSWORD
sudo chmod 600 "$lab/password"
python="$PWD/.venv/bin/python"
testfile="$PWD/tests/integration/disaster_lab.py"
if [[ $1 == source ]]; then
  sudo env AIDEVOPS_DISPOSABLE_HOST=1 AIDEVOPS_TEST_HOST_ROOT=/var/lib/aidevops \
    "$python" -m pytest -q -s "$testfile::test_source"
  # Send only Restic's encrypted files and the non-secret test receipt.
  sudo tar -C "$lab" -cf - repository receipt.json > "$RUNNER_TEMP/disaster.tar"
  echo "digest=$(sha256sum "$RUNNER_TEMP/disaster.tar" | cut -d' ' -f1)" >> "$GITHUB_OUTPUT"
  exit 0
fi
[[ $1 == recover && ${TRANSFER_SHA256:-} =~ ^[0-9a-f]{64}$ ]]
printf '%s  %s\n' "$TRANSFER_SHA256" "$RUNNER_TEMP/disaster.tar" | sha256sum -c -
sudo tar -C "$lab" --no-same-owner -xf "$RUNNER_TEMP/disaster.tar" repository receipt.json
work=$(mktemp -d)
cd "$work"
curl -fsSL --retry 3 -o pebble.tar.gz \
  https://github.com/letsencrypt/pebble/releases/download/v2.10.3/pebble-linux-amd64.tar.gz
echo "7e33cf3e426b67e9e647c44e8cc91683caa8ab331f7a99e5e27fcee291c4c7e2  pebble.tar.gz" | sha256sum -c -
tar -xzf pebble.tar.gz --strip-components=3 pebble-linux-amd64/linux/amd64/pebble
chmod 700 pebble
# Traefik reaches the ACME directory via docker0. Only the host may use the CA's
# management port. HTTP-01 validation uses the actual published ingress on port 80.
gateway=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
[[ $gateway =~ ^[0-9.]+$ ]]
printf '127.0.0.1 web.example.test api.example.test\n' | sudo tee -a /etc/hosts >/dev/null
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 \
  -subj /CN=fixture-directory-ca -keyout ca.key -out directory.pem \
  -addext 'subjectKeyIdentifier=hash' -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -subj /CN=fixture-directory -keyout directory.key -out request.csr
printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid:always\nsubjectKeyIdentifier=hash\n' "IP:$gateway,IP:127.0.0.1" > extensions
openssl x509 -req -in request.csr -CA directory.pem -CAkey ca.key -CAcreateserial \
  -days 2 -extfile extensions -out serving.pem
sudo install -m 600 directory.pem "$lab/directory.pem"
cat > pebble.json <<CONFIG
{"pebble":{
  "listenAddress":"$gateway:14000", "managementListenAddress":"127.0.0.1:15000",
  "certificate":"serving.pem", "privateKey":"directory.key",
  "httpPort":80, "tlsPort":443, "keyAlgorithm":"ecdsa",
  "profiles":{"default":{"description":"Disposable VM","validityPeriod":7776000}}
}}
CONFIG
unset PEBBLE_VA_ALWAYS_VALID PEBBLE_VA_ALWAYS_VALID_DNS
PEBBLE_VA_NOSLEEP=1 PEBBLE_WFE_NONCEREJECT=0 ./pebble -config pebble.json >pebble.log 2>&1 &
ca_pid=$!
trap 'kill "$ca_pid" 2>/dev/null || true' EXIT
curl -fsS --retry-connrefused --retry 5 --cacert directory.pem \
  https://127.0.0.1:15000/roots/0 -o root.pem
openssl x509 -in root.pem -noout -subject -fingerprint -sha256
# No global trust-store modification. Never use the directory TLS key as the
# issuer of the service certificates or disable the ACME validation server.
if ! sudo env AIDEVOPS_DISPOSABLE_HOST=1 SSL_CERT_FILE="$work/root.pem" \
  "$python" "$testfile" "https://$gateway:14000/dir"; then
  echo "ACME activity counts"
  grep -Eic 'challenge|authorization|order' pebble.log || true
  if docker inspect aidevops-ingress >/dev/null 2>&1; then
    docker logs aidevops-ingress 2>&1 | grep -Eio 'unknown authority|connection refused|timeout|unknown flag|field not found|failed to obtain|unable to obtain' | sort | uniq -c || true
  fi
  exit 1
fi
for domain in web.example.test api.example.test; do
  openssl s_client -connect 127.0.0.1:443 -servername "$domain" -verify_return_error \
    -verify_hostname "$domain" -CAfile root.pem -no-CApath -no-CAstore </dev/null 2>/dev/null |
    openssl x509 -noout -subject -issuer -ext subjectAltName -checkend 0 -fingerprint -sha256
  curl -fsS --noproxy '*' --cacert root.pem "https://$domain/health" | jq -e '.version|startswith("source-")' >/dev/null
done
echo "Both freshly issued service certificates and recovery endpoints validated against the private ACME root."
