# Recover a service on a different server

The [separate-server drill](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49149071543)
ran on 13 December 2026. A source VM backed up an application, accepted one
more write and finished its job. A fresh VM recovered the application from
the encrypted repository and the separately held password. It served the
backed-up data over HTTPS and accepted a new write.

This is a disposable, single-application test. The two machines had different
VM UUIDs and kernel boot IDs. Both used GitHub-hosted infrastructure. Placement
on different physical hosts, regions or providers was not established.

## What passed

| Check | Observation |
| --- | --- |
| [Source](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49149071543/job/151191520154) | Two rows at backup time, three after a deliberate later write. The source application used a newly generated version marker. |
| Transfer | The replacement checked the 191,836,298-byte archive against the source job's SHA-256 digest, read every Restic pack and verified the extracted file manifest. |
| [Recovery](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49149071543/job/151192230193) | No existing runner state or managed workload. The replacement checked SQLite integrity, sealed both retained releases and loaded images from the backup. |
| Data | The ordered rows and migration count matched the source fingerprint at backup time. The post-backup write was absent. A new write increased the recovered count from two to three. |
| Runtime | One scheduler was running. The host's fresh stack check and the API and web HTTPS probes passed. |
| Timing | 40.2 seconds from the start of recovery checks through the new write and read. The source receipt was 111 seconds old at that point. |

The 40.2 seconds exclude VM provisioning, package installation, artifact download
and starting the test authority. This measurement does not predict production
recovery time. A periodic logical backup loses writes since the chosen snapshot.
Use a separate point-in-time recovery design if that loss is unacceptable.

The source SQLite copy captured its backup operation in progress. The lab
checked the job identity, revoked copied approvals and explicitly reconciled
the interrupted admission as failed. It registered the externally observed
snapshot, applied a fresh host policy and used the replacement host's own
operator to authorize a new restore plan. It did not replay that backup or
rerun migrations. See [the fixture](../../tests/integration/disaster_lab.py)
and [operator procedure](OPERATIONS.md#host-loss-procedure).

## DNS and certificate evidence

| Path | Result and scope |
| --- | --- |
| [Public site](https://husseinahmad7.github.io/AIdevops-tool/) | On the developer machine, all four A and four AAAA addresses returned the exact published HTML with a trusted certificate. The [independent CI check](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49149071543/job/151191520437) resolved both record types and checked every IPv4 address. That client had no IPv6 route. |
| Public certificate | The observed GitHub Pages wildcard certificate covered the project hostname. Its issuer was Let's Encrypt YR2 and its expiry was 26 February 2027 UTC. GitHub manages that certificate. |
| HTTP-01 | On the replacement VM, Traefik obtained two new certificates from [Pebble](https://github.com/letsencrypt/pebble), one each for the web and API hostnames. The challenge reached the actual ingress on port 80 via loopback. OpenSSL checked each hostname and chain against the ephemeral issuer. The directory used a separate TLS certificate and pinned trust anchor. |
| DNS-01 | In a separate one-off test, Certbot published an ACME TXT value at a disposable [LocalCert](https://localcert.net/dashboard) name. A public resolver returned the exact challenge and Pebble issued a certificate. A loopback TLS 1.3 request with the test CA succeeded. Default trust and a mismatched hostname both failed. |

The DNS-01 client initially saw a cached empty response after the authorities
had published the record. Checking the exact value through a public resolver
before submitting the challenge resolved this. Allow for negative caching
when testing a new name. After the test, LocalCert confirmed deletion. Both
authoritative servers returned no TXT record and the temporary keys were removed.

Pebble is a private test authority. No public certificate order was placed for
the service hostnames. An Internet-facing application still needs independent
checks of its actual DNS targets, public challenge reachability, issuance,
renewal and client trust. See [the certificate setup](README.md#choose-the-https-certificate-source).

## Repeat the two-server test

1. Use a trusted `main` revision. Verify the repository secret
   `AIDEVOPS_DR_LAB_PASSWORD` is unused. Set it to a new, random, lowercase
   64-character hexadecimal value for this drill only. With the GitHub CLI,
   `openssl rand -hex 32 | gh secret set AIDEVOPS_DR_LAB_PASSWORD` sends the
   generated password through stdin.
2. Run [Separate server recovery](https://github.com/husseinahmad7/AIdevops-tool/actions/workflows/disaster-lab.yml)
   on `main`. Run the full workflow for each attempt. It uses fresh hosted
   VMs, pinned actions and the repository's synthetic full-stack fixture.
   The public check assumes the current Pages deployment matches the checkout.
3. Review the source, replacement and public-site jobs separately. The
   [workflow](../../.github/workflows/disaster-lab.yml) transfers only an
   encrypted test repository and a non-secret receipt. Repository artifacts
   can be downloaded by readers. Never use production data or a reused key.
4. After the jobs finish, delete the generated secret and the exact
   `encrypted-test-repository-RUN_ID-ATTEMPT` artifact for this run, including
   on failure. The workflow requests one-day artifact retention as a fallback.

The [first run](https://github.com/husseinahmad7/AIdevops-tool/actions/runs/49148686044)
stopped before recovery because the downloaded Pebble release lacked execute
permission. The successful run checked its pinned SHA-256 digest and explicitly
made the binary executable. Both runs' temporary archives and the disposable
repository password were removed.
