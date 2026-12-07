# Tickbox design (draft for review)

Status: **approved 2026-12-04 with the decisions below; 0.1 built and in nightly use.**

## What it is

Tickbox runs a list of nightly jobs in order, ticks each one **OK** or **FAIL**, keeps going after a failure, and
sends **one summary email** at the end. It replaces the hand-written `master.sh` that most servers grow: a cron line
that calls a shell script that calls everything else, with no record of what failed or how long it took.

Same family as [Shoebox](https://gelvogit.github.io/shoebox-backup/): one Python file, standard library only
(Python 3.8+), an XML config, a `.env` for the mail login, an HTML email with the same look, tests + lint + secret
scan in CI, a GitHub Pages site later.

### Not in scope

- Not a scheduler. Cron (or a systemd timer) starts Tickbox once; Tickbox runs the list. No daemon.
- No parallel jobs in 0.1. Jobs run one after another, in the order written.
- No web UI. The email, a log file and a `status.json` are the outputs.

## Command line

```
tickbox.py --config jobs.xml run           # run every job, write status, send the email
tickbox.py --config jobs.xml run --only backup,certs   # run just these jobs (by name)
tickbox.py --config jobs.xml check         # validate the config and show the plan; runs nothing
tickbox.py --config jobs.xml list          # job names, in order, with their timeouts
tickbox.py --config jobs.xml test-email    # send a sample report to check the mail settings
```

Exit code: number of failed jobs (0 = all good), capped at 100. Same convention as Shoebox.

Cron:

```
0 0 * * * /opt/tickbox-runner/tickbox.py --config /etc/tickbox/jobs.xml run
```

## Config: `jobs.xml`

```xml
<tickbox>
  <config>
    <label>MY_SERVER</label>               <!-- shown in the email subject and heading -->
    <log_dir>/var/log/tickbox</log_dir>     <!-- run log + one log file per job + status.json -->
    <keep_logs_days>30</keep_logs_days>
    <default_timeout>30m</default_timeout>   <!-- s, m or h -->
    <email>on_failure</email>               <!-- always | on_failure | never -->
    <env_file>/etc/tickbox/.env</env_file>  <!-- SMTP settings, like Shoebox -->
  </config>

  <job name="certs">
    <run>certbot renew --quiet</run>
    <timeout>10m</timeout>
  </job>

  <job name="backup">
    <run>/opt/shoebox/shoebox.py --config /etc/shoebox/backupconfig.xml run</run>
    <timeout>3h</timeout>
    <!-- the job's own status file: its summary line goes into the email -->
    <status_json key="subject">/var/log/shoebox/status.json</status_json>
  </job>

  <job name="geocode" if_failed="skip">     <!-- a job that may fail without counting as an error -->
    <run>/srv/app/geocode-retry.sh</run>
    <retries>2</retries>
    <retry_wait>1m</retry_wait>
  </job>

  <job name="prune" after="backup">         <!-- skipped if "backup" failed -->
    <run>/usr/local/bin/prune-old.sh</run>
  </job>
</tickbox>
```

### Job options

| Option | Default | Meaning |
|---|---|---|
| `name` (attribute) | required | Short unique name: letters, digits, `-`, `_` |
| `<run>` | required | The command. Run with `/bin/sh -c`, so pipes and redirects work |
| `<timeout>` | `default_timeout` | Killed after this (TERM, then KILL 30 s later) and marked FAIL (timeout) |
| `<retries>`, `<retry_wait>` | `0`, `1m` | Try again on failure before marking FAIL |
| `<dir>` | `/` | Working directory |
| `<env name="X">` | | Extra environment variables for this job (no secrets in the XML: use the job's own `.env`) |
| `after` (attribute) | | Comma list of jobs that must be OK first, otherwise this one is SKIPPED |
| `if_failed` (attribute) | `error` | `warn` = a failure is a warning, not an error |
| `<status_json key="...">` | | Read a field from a file the job writes and show it in the email |
| `enabled` (attribute) | `yes` | `no` keeps the job in the file without running it |

Results per job: **OK**, **FAIL (exit N)**, **FAIL (timeout)**, **WARN** (failed with `if_failed="warn"`),
**SKIPPED** (an `after` job failed, or `enabled="no"`).

### Output handling

- Each job's stdout + stderr go to `log_dir/YYYY-MM-DD/<name>.log` (the job's own redirects still work).
- The email shows the **last 20 lines** of output for each failed job, so you rarely need to log in.
- `status.json` after every run (written atomically): start, finish, label, and per job the name, result, exit
  code, duration, and the `status_json` field. Easy to read from another script or monitor, like Shoebox's.
- A lock file stops two runs overlapping (a second run exits with an error and a clear message).

## The email

Same look as the Shoebox email (light page, white card, green/kraft accents, round status badge):

- Subject: `Tickbox for MY_SERVER, Jobs: 6, Failed: 0` (filters can match `Failed:` not `0`).
- Badge: "All jobs OK" / "OK, with warnings" / "2 jobs failed".
- Tiles: jobs run, failed, skipped, total time.
- Table: one row per job: name, OK/FAIL pill, duration, the `status_json` summary.
- Under the table: output tail of each failed job, in a monospace box.
- Plain-text version included.
- `email` setting: `always` (the default), `on_failure` for quiet nights, or `never`.

## Safety

- Commands come from a root-owned config; Tickbox refuses to run if `jobs.xml` or the `.env` is writable by
  group/other (same check Shoebox does for its `.env`).
- No secrets in `jobs.xml`; SMTP login only in the `.env` (mode 600). `.env` never in the repo; gitleaks in CI.
- Jobs get a minimal clean environment (`PATH`, `HOME`, `LANG`, plus their `<env>` values), not Tickbox's own,
  so the SMTP password is never passed to a job.

## Decisions (2026-12-04)

1. **Email**: a config setting, `<email>always|on_failure|never</email>`, **default `always`** for now, to see
   what it does.
2. **Retries**: a per-job setting, **default off** (`<retries>0</retries>`).
3. **Name**: just "Tickbox": subject `Tickbox for MY_SERVER, Jobs: 6, Failed: 0`.
4. **Public** once fully tested on a real server (done: in nightly use from 2026-12-07).
