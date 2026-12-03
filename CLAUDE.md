# Apartment automation — project rules

## Commit + publish after EVERY change (required)

After every change to this repo - code, `template.yaml`, config, docs - you
MUST commit it AND publish the mirror, without being asked. Deploying (`sam
deploy`) is a SEPARATE thing: it puts nothing in git, so always publish the
source too, or the only copy of the running system's source is local disk.

- **`github` is the ONLY remote**: `git@github.com:Fougl/apartment.git`
  (public). GitLab was removed 2026-08-29 - its key was never registered, it
  had been stale since 2025-10-07, and it broke every push. Do not re-add it.
- Default branch is `master`; commit directly to `master`.
- **`master` is LOCAL-ONLY and must never be pushed anywhere.** Its early
  history still contains `cert.pem` / `key.pem` / `sigen-ca fiz.p12`, so
  pushing it would publish the eTurizem mTLS private key. GitHub gets a single
  parentless squashed commit on the orphan branch `public` instead.
- Flow after every change:

      git add -A && git commit -m "..."     # verify staged files first
      pwsh scripts/publish-mirror.ps1       # sweeps, rebuilds orphan, pushes

  `publish-mirror.ps1` refuses to run on a dirty tree, sweeps every tracked
  file for credentials, rebuilds `public` from scratch (never branched off
  `master`, or its history comes along), force-pushes it to `github:master`,
  and returns you to `master`. `-DryRun` stops after the sweep.
- Because the mirror is squashed, GitHub is a SNAPSHOT, not history. Local
  `master` is the only place the real history exists - do not delete the clone.
- Two guards make the leak structurally impossible rather than a rule to
  remember. Both are worth re-checking if git behaviour ever looks odd:
  - `.githooks/pre-push` rejects any ref whose history touches `*.pem`/`*.p12`.
    Enable it in a fresh clone with `git config core.hooksPath .githooks`
    (hooksPath is local config and does not travel with a clone).
  - The publish script re-checks the staged file list before committing.

## NEVER commit secrets

Real production credentials live in files that MUST stay out of git (all are in
`.gitignore` — keep them there):

- `aws-serverless/samconfig.toml` — plaintext Smoobu/Cebelca/Nuki/CheckinScan
  tokens + AJPES password in `parameter_overrides`.
- `*.pem` / `*.p12` — the SIGEN-CA / eTurizem mTLS private keys.
- Any `secret*.json` / `sec_tmp.json` — stray dumps from ad-hoc scripts. Write
  temp files to the session scratchpad, not the repo; delete any that land here.

Before committing, glance at `git status`/`git diff --staged` and confirm none of
the above (or any token/password) is staged. The AWS config secret itself lives
in Secrets Manager (`apartment/config`) and is edited via `put-secret-value`,
never through git.

## Public mirror hygiene

`legacy/` holds the pre-serverless Lightsail originals (`smoobu_data_new.py`,
`checkinscan_data.py`, `rclone.conf`, `get_cert.py`, the systemd units, the
Docker/supervisord setup). They carry **live plaintext tokens** — Smoobu,
Cebelca, Nuki, SMS, the Dropbox OAuth token, the SIGEN-CA p12 password — so
the whole folder is gitignored and never published in any form. Keep it that
way; do not "sanitise and commit" those files.

Nothing tracked may contain real phone numbers, the AJPES username/idNO, Nuki
smartlock ids, or the AWS account id — those come from `samconfig.toml`
(gitignored) and Secrets Manager at deploy/run time, and docs use obviously
fake placeholders (`+38640000001`). Before refreshing the public mirror:

    git ls-files | while read f; do grep -nEH "(LIVE_|Bearer [A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{20,}|BEGIN (RSA )?PRIVATE KEY|\+386[0-9]{8}|[0-9]{12})" "$f"; done

(The last alternative catches any bare 12-digit AWS account id. Expect zero
hits; `!Sub`/`!Ref` keep the account id out of the template entirely.)

## Vendored deps / build artifacts stay out of git

`aws-serverless/layers/common/python/` (40MB of pip-installed deps) and
`.aws-sam/` are generated — rebuilt from `requirements.txt` / `sam build`. Only
`requirements.txt` is tracked.
