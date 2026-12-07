<h1><img src="docs/logo.svg" alt="" width="40" height="40" align="top"> Tickbox</h1>

A simple nightly job runner. Runs your jobs in order, ticks each one **OK** or **FAIL**, keeps going after a
failure, and sends **one summary email**.

It replaces the `master.sh` most servers grow: a cron line that calls a shell script that calls everything
else, with no record of what failed, how long it took, or what it printed.

- **One file, no dependencies**: Python 3.8+ standard library. Copy `tickbox.py`, write `jobs.xml`, add a cron line.
- **Jobs in order**: each gets a timeout, optional retries, and can depend on an earlier job (`after="backup"`).
- **One email** with every job's result and time, and the last 20 lines of output of anything that failed.
- **Logs you can read**: one log file per job per run, plus `status.json` for monitoring scripts.
- **Not a scheduler**: cron (or a systemd timer) starts Tickbox once; Tickbox runs the list. No daemon.

Website: https://gelvogit.github.io/tickbox-runner/

> Status: **0.1**, in nightly use on a production server. See [DESIGN.md](DESIGN.md) for the design and decisions.

## Quick start

```
git clone https://github.com/gelvogit/tickbox-runner.git /opt/tickbox-runner
mkdir -p /etc/tickbox
cp /opt/tickbox-runner/jobs.example.xml /etc/tickbox/jobs.xml
cp /opt/tickbox-runner/.env.example     /etc/tickbox/.env
chmod 600 /etc/tickbox/jobs.xml /etc/tickbox/.env
# edit both, then:
/opt/tickbox-runner/tickbox.py check        # validates the config, shows the plan, runs nothing
/opt/tickbox-runner/tickbox.py test-email   # sends a sample report
/opt/tickbox-runner/tickbox.py run          # runs the jobs now
```

Cron (root's crontab):

```
0 0 * * * /opt/tickbox-runner/tickbox.py run > /dev/null
```

`/etc/tickbox/jobs.xml` is the default config (or `jobs.xml` next to `tickbox.py`, or `$TICKBOX_CONFIG`,
or `--config`).

## Commands

| Command | What it does |
|---|---|
| `run` | Runs every job, writes `status.json`, sends the email. Exit code = number of failed jobs (max 100) |
| `run --only backup,certs` | Runs just these jobs |
| `run --no-email`, `run --email-to ADDR` | Skip the email, or send it somewhere else, this time only |
| `check` | Validates the config, checks each command can be found, the log folder and the email settings |
| `list` | The jobs, in order, with their options |
| `test-email` | Sends a made-up report (one job of each kind) to check the email settings and the look |

## jobs.xml

```xml
<tickbox>
  <config>
    <label>MY_SERVER</label>
    <log_dir>/var/log/tickbox</log_dir>
    <default_timeout>30m</default_timeout>
    <email>always</email>
  </config>
  <job name="certs"><run>certbot renew --quiet</run><timeout>10m</timeout></job>
  <job name="backup">
    <run>/opt/shoebox/shoebox.py run</run>
    <timeout>3h</timeout>
    <status_json key="subject">/var/log/shoebox/status.json</status_json>
  </job>
  <job name="prune" after="backup"><run>/usr/local/bin/prune.sh</run></job>
</tickbox>
```

See [`jobs.example.xml`](jobs.example.xml) for every option. Unknown elements and attributes are refused,
so a typo is an error, not a silently ignored setting.

### Config

| Element | Default | Meaning |
|---|---|---|
| `<label>` | required | Name of this server or job list, in the email subject. Letters, digits, `-`, `_` |
| `<log_dir>` | `/var/log/tickbox` | `tickbox.log`, `status.json`, and one folder of job logs per run |
| `<keep_logs_days>` | `30` | Run log folders older than this are deleted (`0` keeps them all) |
| `<default_timeout>` | `30m` | For jobs without their own `<timeout>`. `90s`, `10m`, `3h` |
| `<email>` | `always` | `always`, `on_failure` (only when a job failed or warned) or `never` |
| `<env_file>` | `.env` next to the config | The email settings |
| `<log_max_kb>`, `<log_keep>` | `1024`, `5` | `tickbox.log` rotation |

### Jobs

| Option | Default | Meaning |
|---|---|---|
| `name="..."` | required | Unique; letters, digits, `-`, `_` |
| `<run>` | required | The command, run with `/bin/sh -c` (pipes and redirects work; write `&amp;` for `&`, `&lt;` for `<`) |
| `<timeout>` | `default_timeout` | Past this, the job and every process it started get TERM, then KILL 30 s later: **FAIL (timeout)** |
| `<retries>` | `0` | Try again this many times before marking it FAIL |
| `<retry_wait>` | `1m` | Pause between tries |
| `after="a,b"` | | Only run if these earlier jobs finished OK; otherwise **SKIPPED** |
| `if_failed="warn"` | `error` | A failure is a warning (amber in the email), not an error, and not in the exit code |
| `enabled="no"` | `yes` | Keep the job in the file without running it |
| `<dir>` | `/` | Working directory |
| `<env name="X">value</env>` | | Extra environment variable for this job. **Not for secrets**: the job should read its own `.env` |
| `<status_json key="a.b">/path</status_json>` | | Show a field from a status file the job writes (e.g. Shoebox's `subject`) next to the job in the email. Flagged if the file was not updated by this run |

Each result is **OK**, **FAIL** (exit code, or timeout), **WARN** (failed with `if_failed="warn"`) or **SKIPPED**.

### The environment a job gets

Jobs do **not** inherit Tickbox's environment. They get `PATH`, `HOME`, `LANG`, `LC_ALL`, `TZ`, `USER` and
`LOGNAME` (when set), their own `<env>` values, and `TICKBOX_JOB` (the job name) and `TICKBOX_RUN` (the run
id). The email password is never passed on. Under cron `PATH` is short (`/usr/bin:/bin`): use full paths, or
set `<env name="PATH">` on the job.

## Email

`.env` (mode 600) next to `jobs.xml`; see [`.env.example`](.env.example): `SMTP_HOST`, `SMTP_PORT`,
`SMTP_SECURE` (`tls`, `ssl` or empty), `SMTP_AUTH`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_TO`, `EMAIL_FROM`,
`EMAIL_FROM_NAME`.

Subject: `Tickbox for <label>, Jobs: <N>, Failed: <N>`, so a mail filter can flag `Failed:` other than `0`.
The email shows the result (all OK, with warnings, or N failed), tiles for jobs / OK / failed / duration,
a table of every job (command, result, time, its `status_json` summary), and the last lines of output of each
failed job. A plain-text version is included.

## Logs and status

```
/var/log/tickbox/
  tickbox.log                    one line per job per run (rotated)
  status.json                    the last run, for monitoring scripts
  2026-12-04-0000/certs.log      each job's output (stdout + stderr), per run
  2026-12-04-0000/backup.log
```

`status.json` has `started`, `finished`, `duration_s`, `jobs`, `ok`, `failed`, `skipped`, `warnings`,
`subject`, and `results[]` with each job's `name`, `command`, `result`, `rc`, `attempts`, `secs`, `log`,
`detail`, `summary` and `tail`. It is written after every run (also after `--only`, which it records in `only`).

A lock file stops two runs of the same label overlapping.

## Security

- Tickbox runs whatever `jobs.xml` says, usually as root. It refuses to start if `jobs.xml` or `.env` can be
  changed by anyone but its owner (root or you), and warns if `.env` can be read by other users.
- No secrets in `jobs.xml`. The email login lives only in `.env`, which jobs never see.
- `.env` and `jobs.xml` are in `.gitignore`; CI scans the history with gitleaks.

## Development

```
python3 -m unittest discover -s tests -v
ruff check . && ruff format --check .      # ruff 0.8.6, settings in pyproject.toml
```

MIT licence.
