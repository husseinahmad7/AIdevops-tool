# Free-service review, checked 2026-12-02

[free-for.dev](https://free-for.dev/) and its
[community-maintained source](https://github.com/ripienaar/free-for-dev) are useful
discovery indexes. Provider documentation determines the units, eligibility and
billing behavior. Some directory CI allowances differ from current provider
pages; do not encode directory numbers into deployment policy.

| Candidate | Verified allowance / terms | Fit and constraint |
| --- | --- | --- |
| [CircleCI Free](https://circleci.com/docs/guides/plans-pricing/credits/) | 30,000 credits/month for non-open-source use; 1 GB transfer and 2 GB-months storage included. Excess storage/transfer consumes credits; personal builds stop at zero. | Candidate for private application builds. Convert the actual executor's credit rate before comparing minutes. Docker/systemd acceptance needs a suitable disposable VM executor, not an assumption about a container job. |
| [Google Cloud Build](https://cloud.google.com/build/pricing) | Promotional 2,500 build-minutes/month per billing account, limited to default-pool e2-standard-2. Additional minutes and network egress can be charged. | Candidate for build jobs. Artifact storage and the billing account remain separate concerns. A managed build step does not establish systemd/reboot conformance. |
| [Buildkite Free](https://buildkite.com/pricing/) | Up to 2,000 Linux AMD64 **vCPU-minutes**/month, Small shape only; up to five users and ten concurrent jobs. [Limits](https://buildkite.com/docs/platform/limits) distinguish Free from its trial. | Candidate for a small build pipeline. Multiply job duration by allocated vCPUs; a vCPU-minute is not a job-minute. Check account quotas and executor privileges before moving the acceptance suite. |
| [GitHub Actions self-hosted](https://docs.github.com/en/actions/concepts/billing-and-usage) | Current documentation lists self-hosted usage as free. | The operator pays for and maintains the machines. This still depends on GitHub as the scheduler. Keep untrusted PRs on disposable build hosts and production credentials at the deployment boundary. |
| [Cloudflare R2 Standard](https://developers.cloudflare.com/r2/pricing/) | 10 GB-month storage, one million Class A and ten million Class B operations/month; no egress bandwidth fee. Free tier excludes Infrequent Access. | Candidate S3-compatible destination for encrypted Restic backups. Requests/storage above the allowance can bill. A free tier is neither immutable retention nor proof of a successful off-host restore. |
| [Healthchecks.io Hobbyist](https://healthchecks.io/pricing/) | Twenty jobs with 100 ping-log entries per job. | Candidate for externally detecting missing scheduled backup/verification runs. Send success only after observed success. Ping URLs are credentials and must remain host secrets. No integration or account has been created. |
| [Shipfox](https://www.shipfox.io/pricing) | Cloud offers $10 introductory credits usable within thirty days, then metered runner/model charges. Community software is free to host yourself. | This is not a recurring free hosted CI allowance. Self-hosting still costs compute and model usage. |

The shortlist is an engineering assessment, not a benchmark or a claim that an
account in this location can onboard. The cited allowance pages do not establish
universal no-card signup or account eligibility. Verify the chosen account's
conditions and spending controls before provisioning. No new paid/free account,
provider credential, storage bucket, deployment, or external notification was
created during this review.

## Apply the useful part first

Use the selective CI workflow already in this repository before moving providers.
It removes tenfold repeated formatting and avoids the entire legacy matrix for
runner-only changes. Measure aggregate job time, per-job rounding, executor units,
artifact bytes and retention, cache storage, and egress separately. A denied or
missing billing API response means unknown usage, not zero cost.

Keep build and deployment independent: build once on a laptop or disposable build
runner, retain the sealed artifact identity, and transfer it with AIdevops over
SSH. Staging and production should promote the same artifact; independent host
policies and immutable secret references select runtime configuration. Switching
CI does not itself authorize deployment or satisfy a different provider's trust
requirements. Local CLI deployment continues to require neither GitHub nor GitLab.

For a provider pilot, first run core tests, then build/export the executable
fixture, then run Docker acceptance on a deliberately disposable real Docker
host. Keep application deployment authorization separate. R2 backup and
Healthchecks monitoring are candidates for a subsequent integration, not enabled
features; off-host recovery and missing-heartbeat behavior need their own tests.

## Scheduled checks revisited, 2026-12-13

The [free-for.dev source](https://github.com/ripienaar/free-for-dev#monitoring)
lists Healthchecks.io for background tasks. Its [Hobbyist plan](https://healthchecks.io/pricing/)
still lists 20 jobs and 100 entries per job. This can help detect a missed
daily backup. A signal from the same machine cannot independently establish that
a remote restore works. The example uses a local heartbeat after a committed
database write. It sends no public pings and requires no monitoring account.
