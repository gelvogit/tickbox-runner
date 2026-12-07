# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org/); while the version is 0.x,
a minor release can change the config format, and says so here.

## 0.1.0 - 2026-12-04

First version.

- Runs the jobs in `jobs.xml` in order, keeps going after a failure, one summary email (HTML + plain text).
- Per job: `<timeout>` (stops the whole process group), `<retries>` + `<retry_wait>` (off by default),
  `after="..."`, `if_failed="warn"`, `enabled="no"`, `<dir>`, `<env>`, `<status_json key="...">`.
- `<email>always|on_failure|never</email>` (default `always`).
- One log per job per run, `tickbox.log`, `status.json`, old run logs pruned after `keep_logs_days`.
- Jobs get a clean environment (never the email login). Refuses a config or `.env` that other users can change.
- Commands: `run [--only a,b] [--no-email] [--email-to]`, `check`, `list`, `test-email`.
