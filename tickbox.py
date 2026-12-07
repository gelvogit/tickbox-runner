#!/usr/bin/env python3
"""Tickbox - a simple nightly job runner: runs your jobs in order, ticks each one OK or FAIL, and sends one email.

Cron starts Tickbox once; Tickbox runs the jobs in jobs.xml one after another, keeps going after a failure, stops
any job that runs past its timeout, keeps each job's output in its own log, and sends one summary email with the
tail of every failed job's output. Exit code = the number of failed jobs (0 = all good).

Python 3.8+, standard library only. Run `tickbox.py --help`.
"""

import argparse
import datetime as dt
import fcntl
import html
import json
import os
import re
import shlex
import shutil
import signal
import smtplib
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from email.utils import formataddr, formatdate

VERSION = "0.1.0"
HERE = os.path.dirname(os.path.realpath(__file__))
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")  # job names and the label
VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")  # environment variable names
RUN_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-\d{4}(\d{2})?$")  # run id, e.g. 2026-12-04-0000
DUR_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smh]?)$")
TRUE_WORDS, FALSE_WORDS = {"y", "yes", "true", "1"}, {"n", "no", "false", "0"}
EMAIL_MODES = ("always", "on_failure", "never")
TAIL_LINES = 20  # lines of a failed job's output shown in the email
KILL_GRACE = 30  # seconds between TERM and KILL for a job past its timeout
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME")  # all a job inherits from Tickbox
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SH_BUILTINS = {"cd", "exec", "exit", "export", "set", "test", "[", "true", "false", ":", ".", "echo", "printf"}

# Elements and attributes Tickbox knows: anything else in jobs.xml is refused (a typo would otherwise be ignored)
XML_ELEMENTS = {
    "tickbox": {"config", "job"},
    "config": {
        "label",
        "log_dir",
        "keep_logs_days",
        "default_timeout",
        "email",
        "env_file",
        "log_max_kb",
        "log_keep",
    },
    "job": {"run", "timeout", "retries", "retry_wait", "dir", "env", "status_json"},
}
XML_ATTRS = {"job": {"name", "enabled", "after", "if_failed"}, "env": {"name"}, "status_json": {"key"}}


class TickboxError(Exception):
    pass


# ----------------------------------------------------------------------------------------------- .env
def load_env(path):
    """Read KEY=VALUE lines (optional quotes, # comments). Values are never printed."""
    env = {}
    if not path or not os.path.exists(path):
        return env
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            env[k] = v
    return env


def check_private(path, what, secret=False):
    """Refuse a config or .env that someone other than its owner (root or us) could change: Tickbox runs its
    commands, often as root. Returns a warning for a secrets file other users can read."""
    st = os.stat(path)
    if st.st_uid not in (0, os.getuid()):
        raise TickboxError(
            "%s %s is owned by another user (uid %d): it must be yours or root's" % (what, path, st.st_uid)
        )
    if st.st_mode & 0o022:
        raise TickboxError(
            "%s %s can be changed by other users (mode %03o): run chmod go-w %s"
            % (what, path, st.st_mode & 0o777, shlex.quote(path))
        )
    if secret and st.st_mode & 0o044:
        return "%s %s can be read by other users (mode %03o): run chmod 600 on it" % (what, path, st.st_mode & 0o777)
    return None


# --------------------------------------------------------------------------------------------- config
def _text(node, tag, default=""):
    el = node.find(tag) if node is not None else None
    return (el.text or "").strip() if el is not None and el.text is not None else default


def _int(node, tag, default, where=""):
    v = _text(node, tag)
    try:
        n = int(v) if v != "" else default
    except ValueError:
        raise TickboxError("<%s>%s must be a whole number, got %r" % (tag, where, v)) from None
    if n < 0:
        raise TickboxError("<%s>%s cannot be negative, got %d" % (tag, where, n))
    return n


def parse_bool(value, where, default=False):
    """y/yes/true/1 or n/no/false/0 (any case); empty means the default."""
    v = (value or "").strip().lower()
    if not v:
        return default
    if v in TRUE_WORDS:
        return True
    if v in FALSE_WORDS:
        return False
    raise TickboxError("%s must be yes or no, got %r" % (where, value))


def parse_duration(value, where, default=None):
    """90, 90s, 10m, 3h (decimals allowed) -> seconds."""
    v = (value or "").strip().lower()
    if not v:
        return default
    m = DUR_RE.match(v)
    if not m:
        raise TickboxError("%s must be a time like 90s, 10m or 3h, got %r" % (where, value))
    secs = float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    if secs <= 0:
        raise TickboxError("%s must be more than 0, got %r" % (where, value))
    return secs


def check_elements(node, path=""):
    """Refuse elements and attributes Tickbox does not know (a typo would otherwise be silently ignored)."""
    here = "%s<%s>" % (path, node.tag)
    for attr in node.attrib:
        if attr not in XML_ATTRS.get(node.tag, set()):
            raise TickboxError("unknown attribute %s=%r on %s" % (attr, node.attrib[attr], here))
    allowed = XML_ELEMENTS.get(node.tag, set())
    for child in node:
        if not isinstance(child.tag, str):  # comments
            continue
        if child.tag not in allowed:
            hint = ""
            if child.tag.lower().startswith(("smtp", "email_")):
                hint = ": the email login goes in .env (SMTP_HOST, EMAIL_TO, ...; see .env.example)"
            elif not allowed:
                hint = ": <%s> takes plain text" % node.tag
            raise TickboxError("unknown element <%s> in %s%s" % (child.tag, here, hint))
        check_elements(child, here)


class Job:
    def __init__(self, node, default_timeout):
        self.name = node.get("name", "").strip()
        if not NAME_RE.match(self.name):
            raise TickboxError(
                'every <job> needs a name="..." of letters, digits, - and _ (got %r)' % node.get("name", "")
            )
        w = " of job %s" % self.name
        self.command = _text(node, "run")
        if not self.command:
            raise TickboxError("job %s has no <run> command" % self.name)
        self.enabled = parse_bool(node.get("enabled"), "enabled=" + w.strip(), default=True)
        self.after = [a.strip() for a in node.get("after", "").split(",") if a.strip()]
        self.if_failed = (node.get("if_failed") or "error").strip().lower()
        if self.if_failed not in ("error", "warn"):
            raise TickboxError("if_failed%s must be error or warn, got %r" % (w, self.if_failed))
        self.timeout = parse_duration(_text(node, "timeout"), "<timeout>" + w, default_timeout)
        self.retries = _int(node, "retries", 0, w)
        self.retry_wait = parse_duration(_text(node, "retry_wait"), "<retry_wait>" + w, 60)
        d = _text(node, "dir") or "/"
        if not os.path.isabs(d):
            raise TickboxError("<dir>%s must be an absolute path, got %r" % (w, d))
        self.dir = d
        self.env = {}
        for e in node.findall("env"):
            k = (e.get("name") or "").strip()
            if not VAR_RE.match(k):
                raise TickboxError("<env name=...>%s must be a variable name, got %r" % (w, k))
            self.env[k] = (e.text or "").strip()
        self.status_json = None
        sj = node.find("status_json")
        if sj is not None:
            path, key = (sj.text or "").strip(), (sj.get("key") or "").strip()
            if not os.path.isabs(path) or not key:
                raise TickboxError('<status_json key="field">/absolute/path</status_json>%s needs both' % w)
            self.status_json = (path, key)


class Config:
    """jobs.xml (what to run) + .env (the email login)."""

    def __init__(self, xml_path, env_path=None, check_perms=True):
        self.path = os.path.abspath(xml_path)
        self.warnings = []
        if not os.path.exists(self.path):
            raise TickboxError("no config at %s (copy jobs.example.xml)" % self.path)
        if check_perms:
            check_private(self.path, "config")
        try:
            root = ET.parse(self.path).getroot()
        except (OSError, ET.ParseError) as e:
            raise TickboxError("cannot read %s: %s" % (self.path, e)) from None
        if root.tag != "tickbox":
            raise TickboxError("%s: the top element must be <tickbox>, not <%s>" % (self.path, root.tag))
        check_elements(root)
        c = root.find("config")
        if c is None:
            raise TickboxError("%s has no <config> section" % self.path)

        self.label = _text(c, "label")
        if not NAME_RE.match(self.label):
            raise TickboxError("<label> must be letters, digits, - and _ (got %r)" % self.label)
        self.log_dir = os.path.normpath(_text(c, "log_dir") or "/var/log/tickbox")
        if not os.path.isabs(self.log_dir):
            raise TickboxError("<log_dir> must be an absolute path, got %r" % self.log_dir)
        self.keep_logs_days = _int(c, "keep_logs_days", 30)
        self.log_max_bytes = max(_int(c, "log_max_kb", 1024), 1) * 1024
        self.log_keep = _int(c, "log_keep", 5)
        self.default_timeout = parse_duration(_text(c, "default_timeout"), "<default_timeout>", 1800)
        self.email_mode = (_text(c, "email") or "always").lower()
        if self.email_mode not in EMAIL_MODES:
            raise TickboxError("<email> must be one of %s, got %r" % (", ".join(EMAIL_MODES), self.email_mode))

        self.jobs = [Job(n, self.default_timeout) for n in root.findall("job")]
        if not self.jobs:
            raise TickboxError("%s has no <job> to run" % self.path)
        seen = set()
        for j in self.jobs:
            if j.name in seen:
                raise TickboxError("job names must be unique: %s is used twice" % j.name)
            for a in j.after:
                if a not in seen:
                    raise TickboxError(
                        "job %s has after=%r, but no job called %s comes before it (jobs run in the order written)"
                        % (j.name, a, a)
                    )
            seen.add(j.name)

        # The email login: .env only (it holds a password)
        env_file = _text(c, "env_file")
        self.env_path = env_path or env_file or os.path.join(os.path.dirname(self.path), ".env")
        if os.path.exists(self.env_path) and check_perms:
            w = check_private(self.env_path, ".env", secret=True)
            if w:
                self.warnings.append(w)
        env = load_env(self.env_path)
        port = env.get("SMTP_PORT", "").strip() or "587"
        if not port.isdigit():
            raise TickboxError("SMTP_PORT in .env must be a number, got %r" % port)
        self.email = {
            "server": env.get("SMTP_HOST", "").strip(),
            "port": int(port),
            "secure": env.get("SMTP_SECURE", "").strip().lower(),
            "auth": parse_bool(env.get("SMTP_AUTH"), "SMTP_AUTH in .env", default=True),
            "username": env.get("SMTP_USERNAME", "").strip(),
            "password": env.get("SMTP_PASSWORD", ""),
            "to": env.get("EMAIL_TO", "").strip(),
            "from": env.get("EMAIL_FROM", "").strip(),
            "from_name": env.get("EMAIL_FROM_NAME", "").strip() or "Tickbox",
        }
        if self.email["secure"] not in ("", "tls", "ssl"):
            raise TickboxError("SMTP_SECURE in .env must be tls, ssl or empty, got %r" % self.email["secure"])

    def email_ready(self):
        e = self.email
        return bool(e["server"] and e["to"] and e["from"])


# -------------------------------------------------------------------------------------------- helpers
def dur(s):
    if s is None:
        return ""
    s = int(round(s))
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm %02ds" % (s // 60, s % 60)
    return "%dh %02dm" % (s // 3600, s % 3600 // 60)


def rotate_log(path, max_bytes, keep):
    """Once the log passes max_bytes, shift it to .1 (.1 to .2, ...) and keep `keep` old logs."""
    if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
        return False
    for i in range(keep, 0, -1):
        older = "%s.%d" % (path, i)
        if i == keep:
            if os.path.exists(older):
                os.remove(older)
        elif os.path.exists(older):
            os.replace(older, "%s.%d" % (path, i + 1))
    if keep:
        os.replace(path, path + ".1")
    else:
        os.remove(path)
    return True


def tail(path, lines=TAIL_LINES, max_bytes=65536):
    """The last lines of a file (reads at most max_bytes from the end), as text."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    out = text.split("\n")
    if out and out[-1] == "":
        out.pop()
    if size > max_bytes and out:
        out.pop(0)  # probably cut mid-line
    return out[-lines:]


def read_key(path, key):
    """A field from a JSON file, by dotted key (a.b.c); list items by number (steps.0.name)."""
    with open(path) as f:
        v = json.load(f)
    for part in key.split("."):
        if isinstance(v, list) and part.isdigit() and int(part) < len(v):
            v = v[int(part)]
        elif isinstance(v, dict) and part in v:
            v = v[part]
        else:
            raise KeyError(key)
    return v if isinstance(v, str) else json.dumps(v)


def job_env(job, run_id):
    """A clean environment: a few basics from Tickbox's own (never the email login), plus the job's <env>."""
    env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
    env.setdefault("PATH", DEFAULT_PATH)
    env.update(job.env)
    env["TICKBOX_JOB"] = job.name
    env["TICKBOX_RUN"] = run_id
    return env


def _kill(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop(proc, grace):
    """TERM the job's whole process group, then KILL it if it is still there after `grace` seconds."""
    _kill(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        _kill(proc, signal.SIGKILL)
        proc.wait()


def _terminate(signum, frame):
    raise KeyboardInterrupt


# ------------------------------------------------------------------------------------------------ run
class Run:
    def __init__(self, cfg, only=None, email_to=None, no_email=False):
        self.cfg, self.only, self.email_to, self.no_email = cfg, only, email_to, no_email
        self.started = dt.datetime.now()
        self.run_id = self.started.strftime("%Y-%m-%d-%H%M")
        self.run_dir = os.path.join(cfg.log_dir, self.run_id)
        if os.path.exists(self.run_dir):
            self.run_id = self.started.strftime("%Y-%m-%d-%H%M%S")
            self.run_dir = os.path.join(cfg.log_dir, self.run_id)
        self.log_file = os.path.join(cfg.log_dir, "tickbox.log")
        self.status_file = os.path.join(cfg.log_dir, "status.json")
        self.warnings = list(cfg.warnings)
        self.results = []
        self.proc = None
        self.logf = None
        self.finished = None

    def log(self, msg):
        line = "%s %s" % (dt.datetime.now().strftime("%F %T"), msg)
        print(line, flush=True)
        if self.logf:
            self.logf.write(line + "\n")
            self.logf.flush()

    def execute(self):
        """Run every job; returns the number of failed jobs."""
        os.makedirs(self.run_dir, exist_ok=True)
        rotate_log(self.log_file, self.cfg.log_max_bytes, self.cfg.log_keep)
        self.logf = open(self.log_file, "a")
        old_term = signal.signal(signal.SIGTERM, _terminate)
        try:
            self.log("START %s (tickbox %s, %d jobs%s)" % (self.cfg.label, VERSION, len(self.cfg.jobs), self._only()))
            for job in self.cfg.jobs:
                if self.only and job.name not in self.only:
                    continue
                self.results.append(self.run_job(job))
            self.prune()
        except KeyboardInterrupt:
            if self.proc and self.proc.poll() is None:
                stop(self.proc, KILL_GRACE)
            self.warnings.append("Tickbox was stopped (signal) before every job had run")
            self.log("STOPPED by a signal")
        finally:
            signal.signal(signal.SIGTERM, old_term)
            self.finished = dt.datetime.now()
            st = self.status()
            self.write_status(st)
            self.maybe_email(st)
            self.log("END %s: %d failed, %d warnings" % (self.cfg.label, st["failed"], len(st["warnings"])))
            self.logf.close()
            self.logf = None
        return st["failed"]

    def _only(self):
        return ", only " + ",".join(self.only) if self.only else ""

    def run_job(self, job):
        r = {
            "name": job.name,
            "command": job.command,
            "result": "SKIPPED",
            "rc": None,
            "attempts": 0,
            "started": dt.datetime.now().strftime("%F %T"),
            "secs": 0,
            "log": os.path.join(self.run_dir, job.name + ".log"),
            "detail": "",
            "summary": "",
            "tail": [],
        }
        if not job.enabled:
            r["detail"] = "disabled in the config"
            self.log("SKIP %s (disabled)" % job.name)
            return r
        done = {x["name"]: x["result"] for x in self.results}
        blocked = [a for a in job.after if a in done and done[a] != "OK"]
        if blocked:
            r["detail"] = "%s did not finish OK" % ", ".join(blocked)
            self.log("SKIP %s (%s)" % (job.name, r["detail"]))
            return r

        t0 = time.time()
        rc, timed_out = None, False
        with open(r["log"], "ab") as out:
            for attempt in range(1, job.retries + 2):
                r["attempts"] = attempt
                if attempt > 1:
                    self.log(
                        "RETRY %s in %s (attempt %d of %d)" % (job.name, dur(job.retry_wait), attempt, job.retries + 1)
                    )
                    time.sleep(job.retry_wait)
                out.write(
                    (
                        "--- %s %s attempt %d: %s\n"
                        % (dt.datetime.now().strftime("%F %T"), job.name, attempt, job.command)
                    ).encode()
                )
                out.flush()
                rc, timed_out = self._spawn(job, out)
                if rc == 0:
                    break
        r["secs"] = round(time.time() - t0, 1)
        r["rc"] = "timeout" if timed_out else rc
        if rc == 0:
            r["result"] = "OK"
        else:
            r["result"] = "WARN" if job.if_failed == "warn" else "FAIL"
            r["detail"] = "stopped after %s (timeout)" % dur(job.timeout) if timed_out else "exit code %s" % rc
            r["tail"] = tail(r["log"])
            if job.retries:
                r["detail"] += ", %d attempts" % r["attempts"]
        if job.status_json:
            r["summary"] = self.summary(job, t0)
        self.log("%-4s %s (%s%s)" % (r["result"], job.name, dur(r["secs"]), ", " + r["detail"] if r["detail"] else ""))
        return r

    def _spawn(self, job, out):
        """Start the job in its own process group (so a timeout stops its children too) and wait for it."""
        try:
            self.proc = subprocess.Popen(
                ["/bin/sh", "-c", job.command],
                cwd=job.dir,
                env=job_env(job, self.run_id),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as e:
            out.write(("tickbox: could not start the job: %s\n" % e).encode())
            return 127, False
        try:
            return self.proc.wait(timeout=job.timeout), False
        except subprocess.TimeoutExpired:
            out.write(("\ntickbox: stopped after %s (timeout)\n" % dur(job.timeout)).encode())
            out.flush()
            stop(self.proc, KILL_GRACE)
            return self.proc.returncode, True
        finally:
            self.proc = None

    def summary(self, job, t0):
        path, key = job.status_json
        try:
            if os.path.getmtime(path) < t0 - 1:
                return "(%s was not updated by this run)" % os.path.basename(path)
            return read_key(path, key)[:300]
        except (OSError, ValueError, KeyError) as e:
            return "(cannot read %s from %s: %s)" % (key, path, type(e).__name__)

    def prune(self):
        """Delete run log folders older than keep_logs_days."""
        if not self.cfg.keep_logs_days:
            return
        cutoff = (self.started - dt.timedelta(days=self.cfg.keep_logs_days)).date()
        for d in sorted(os.listdir(self.cfg.log_dir)):
            m = RUN_RE.match(d)
            p = os.path.join(self.cfg.log_dir, d)
            if not m or not os.path.isdir(p):
                continue
            if dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
                self.log("PRUNE %s" % p)

    def status(self):
        res = self.results
        failed = sum(1 for r in res if r["result"] == "FAIL")
        warns = list(self.warnings) + [
            "%s failed (%s), allowed by if_failed=warn" % (r["name"], r["detail"]) for r in res if r["result"] == "WARN"
        ]
        return {
            "tickbox": VERSION,
            "label": self.cfg.label,
            "host": socket.getfqdn(),
            "run": self.run_id,
            "only": self.only or [],
            "started": self.started.strftime("%F %T"),
            "finished": self.finished.strftime("%F %T"),
            "duration_s": round((self.finished - self.started).total_seconds()),
            "jobs": len(res),
            "ok": sum(1 for r in res if r["result"] == "OK"),
            "failed": failed,
            "skipped": sum(1 for r in res if r["result"] == "SKIPPED"),
            "warnings": warns,
            "subject": subject(self.cfg.label, len(res), failed),
            "results": res,
            "log": self.log_file,
            "run_dir": self.run_dir,
        }

    def write_status(self, st):
        tmp = self.status_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, self.status_file)

    def maybe_email(self, st):
        mode = self.cfg.email_mode
        if self.no_email or mode == "never":
            return
        if mode == "on_failure" and not (st["failed"] or st["warnings"]):
            self.log("     email skipped (email=on_failure, nothing failed)")
            return
        err = send_email(self.cfg, st, self.email_to)
        self.log("FAIL email: %s" % err if err else "OK   email to %s" % (self.email_to or self.cfg.email["to"]))


def subject(label, jobs, failed):
    return "Tickbox for %s, Jobs: %d, Failed: %d" % (label, jobs, failed)


def send_email(cfg, st, to=None):
    """Send the report; returns None, or what went wrong."""
    e = cfg.email
    to = to or e["to"]
    if not (e["server"] and to and e["from"]):
        return "not configured (SMTP_HOST, EMAIL_TO and EMAIL_FROM in %s)" % cfg.env_path
    text = report_text(st)
    try:
        page = report_html(st)
    except Exception as ex:  # never lose the report because of the HTML
        page = None
        text += "\n(The HTML report failed: %s. This is the plain-text version.)\n" % ex
    msg = EmailMessage()
    msg["From"] = formataddr((e["from_name"], e["from"]))
    msg["To"] = to
    msg["Subject"] = st["subject"]
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(text)
    if page:
        msg.add_alternative(page, subtype="html")
    try:
        cls = smtplib.SMTP_SSL if e["secure"] == "ssl" else smtplib.SMTP
        with cls(e["server"], e["port"], timeout=60) as s:
            if e["secure"] == "tls":
                s.starttls()
            if e["auth"]:
                s.login(e["username"], e["password"])
            s.send_message(msg)
    except (OSError, smtplib.SMTPException) as ex:
        return "%s: %s" % (type(ex).__name__, str(ex)[:200])
    return None


# ------------------------------------------------------------------------------------------- reports
def report_text(st):
    out = [
        st["subject"],
        "",
        "Host:     %s" % st["host"],
        "Run:      %s%s" % (st["run"], " (only %s)" % ",".join(st["only"]) if st["only"] else ""),
        "Started:  %s" % st["started"],
        "Finished: %s (%s)" % (st["finished"], dur(st["duration_s"])),
        "",
    ]
    if st["warnings"]:
        out += ["Warnings:"] + ["  " + w for w in st["warnings"]] + [""]
    out.append("Jobs:")
    for r in st["results"]:
        out.append("  %-8s %-24s %9s  %s" % (r["result"], r["name"], dur(r["secs"]), r["detail"]))
        if r["summary"]:
            out.append("  %8s %s" % ("", r["summary"]))
    for r in st["results"]:
        if r["tail"]:
            out += ["", "--- %s: last %d lines of %s" % (r["name"], len(r["tail"]), r["log"])] + r["tail"]
    out += ["", "Log: %s" % st["log"]]
    return "\n".join(out) + "\n"


# Colours and fonts shared with Shoebox (same family). Inline styles and tables only: mail clients drop <style>
# blocks, web fonts and SVG, so the logo is drawn with table cells.
BG, SURFACE, INK, MUTED, LINE = "#f5f7f9", "#ffffff", "#16202a", "#566272", "#dce2e8"
ACCENT, ACCENT_SOFT, KRAFT = "#2f6f5e", "#e3efea", "#b58a5a"
RED, RED_SOFT, AMBER, AMBER_SOFT, GREY, GREY_SOFT = "#b42318", "#fdecea", "#8a5a00", "#fdf3d7", "#566272", "#eef1f4"
SANS = "Inter,-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
DISPLAY = "'Space Grotesk',-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
TD = 'style="padding:10px 8px;border-bottom:1px solid %s;vertical-align:top;overflow-wrap:anywhere"' % LINE
TH = (
    'style="padding:0 8px 8px;border-bottom:1px solid %s;text-align:left;font-size:12px;font-weight:600;color:%s;'
    'text-transform:uppercase;letter-spacing:.06em;white-space:nowrap"' % (LINE, MUTED)
)
TDR = (
    'style="padding:10px 8px;border-bottom:1px solid %s;vertical-align:top;text-align:right;white-space:nowrap;'
    'color:%s"' % (LINE, MUTED)
)
esc = html.escape
PILLS = {
    "OK": (ACCENT, ACCENT_SOFT, "OK"),
    "FAIL": (RED, RED_SOFT, "FAILED"),
    "WARN": (AMBER, AMBER_SOFT, "WARNING"),
    "SKIPPED": (GREY, GREY_SOFT, "SKIPPED"),
}


def _code(text, colour=INK, size=14):
    """Monospace text; the empty spans around dots stop mail clients turning names like site.com into links."""
    return '<span style="font-family:%s;font-size:%dpx;color:%s">%s</span>' % (
        MONO,
        size,
        colour,
        esc(str(text)).replace(".", "<span>.</span>"),
    )


def _pill(result, rc=None):
    colour, soft, text = PILLS.get(result, PILLS["FAIL"])
    if rc == "timeout":
        text = "TIMED OUT"
    return (
        '<span style="display:inline-block;padding:2px 9px;border-radius:999px;white-space:nowrap;'
        'background:%s;color:%s;font-size:12px;font-weight:600;letter-spacing:.03em">%s</span>'
        % (soft, colour, esc(text))
    )


def _section(title, body, note=""):
    return '<h2 style="margin:30px 0 4px;font-family:%s;font-size:19px;font-weight:700;color:%s">%s</h2>%s%s' % (
        DISPLAY,
        INK,
        esc(title),
        '<p style="margin:0 0 12px;color:%s;font-size:14px;line-height:1.5">%s</p>' % (MUTED, note)
        if note
        else '<div style="height:8px"></div>',
        body,
    )


def _table(head, rows, right=()):
    h = "".join(
        "<th %s>%s</th>" % (TH.replace("text-align:left", "text-align:right") if n in right else TH, esc(x))
        for n, x in enumerate(head)
    )
    b = "".join(
        "<tr>%s</tr>" % "".join("<td %s>%s</td>" % (TDR if n in right else TD, c) for n, c in enumerate(r))
        for r in rows
    )
    return (
        '<table role="presentation" cellspacing="0" cellpadding="0" '
        'style="border-collapse:collapse;width:100%%;font-size:15px">'
        "<tr>%s</tr>%s</table>" % (h, b)
    )


def _tile(label, value, sub=""):
    return (
        '<td style="padding:12px 14px;background:%s;border:1px solid %s;border-radius:10px;width:25%%;'
        'vertical-align:top">'
        '<div style="font-size:12px;font-weight:600;color:%s;text-transform:uppercase;letter-spacing:.06em">%s</div>'
        '<div style="font-family:%s;font-size:22px;font-weight:700;color:%s;margin-top:4px">%s</div>'
        '<div style="font-size:13px;color:%s;margin-top:2px">%s</div></td>'
        % (BG, LINE, MUTED, esc(label), DISPLAY, INK, esc(value), MUTED, esc(sub))
    )


def _logo():
    """The Tickbox mark: a green box with a white tick, built from a table cell so every client shows it."""
    return (
        '<div style="width:28px;height:28px;border-radius:6px;background:%s;color:#ffffff;font-size:19px;'
        'font-weight:700;line-height:28px;text-align:center;border-bottom:3px solid %s">&#10003;</div>'
        % (ACCENT, KRAFT)
    )


def report_html(st):
    failed, jobs = st["failed"], st["jobs"]
    if failed == 0:
        colour, soft, mark, title = ACCENT, ACCENT_SOFT, "&#10003;", "All jobs OK"
        if st["warnings"]:
            colour, soft, mark, title = AMBER, AMBER_SOFT, "!", "All jobs OK, with warnings"
    else:
        colour, soft, mark = RED, RED_SOFT, "&#10007;"
        title = "%d job%s failed" % (failed, "" if failed == 1 else "s")
    only = " &middot; only %s" % esc(",".join(st["only"])) if st["only"] else ""
    p = [
        '<div style="font-family:%s;max-width:760px;margin:0 auto;color:%s;font-size:15px;line-height:1.45">'
        % (SANS, INK),
        '<table role="presentation" cellspacing="0" cellpadding="0" style="width:100%%;border-collapse:collapse;'
        'margin:4px 0 14px"><tr>'
        '<td style="width:38px;vertical-align:middle">%s</td>'
        '<td style="vertical-align:middle;font-family:%s;font-size:20px;font-weight:700;color:%s">Tickbox</td>'
        '<td style="vertical-align:middle;text-align:right;font-size:13px;color:%s">%s</td></tr></table>'
        % (_logo(), DISPLAY, INK, MUTED, _code(st["label"], MUTED, 13)),
        '<div style="background:%s;border:1px solid %s;border-radius:14px;overflow:hidden">' % (SURFACE, LINE),
        '<div style="height:5px;background:%s"></div>' % colour,
        '<div style="padding:22px 22px 8px">',
        '<table role="presentation" cellspacing="0" cellpadding="0" style="border-collapse:collapse"><tr>'
        '<td style="vertical-align:middle;padding-right:12px"><div style="width:40px;height:40px;border-radius:999px;'
        'background:%s;color:%s;font-size:22px;font-weight:700;line-height:40px;text-align:center">%s</div></td>'
        '<td style="vertical-align:middle"><div style="font-family:%s;font-size:28px;font-weight:700;color:%s;'
        'line-height:1.1">%s</div><div style="font-size:14px;color:%s;margin-top:3px">Run %s &middot; finished %s%s'
        "</div></td></tr></table>"
        % (soft, colour, mark, DISPLAY, INK, title, MUTED, esc(st["run"]), esc(st["finished"][11:16]), only),
    ]
    if st["warnings"]:
        p.append(
            '<div style="background:%s;border-left:4px solid %s;border-radius:8px;padding:12px 14px;margin-top:18px;'
            'color:%s;font-size:14px"><b>Warnings</b><br>%s</div>'
            % (AMBER_SOFT, AMBER, AMBER, "<br>".join(esc(w) for w in st["warnings"]))
        )
    p.append(
        '<table role="presentation" cellspacing="6" cellpadding="0" '
        'style="width:100%%;border-collapse:separate;margin:16px -6px 0"><tr>%s%s</tr><tr>%s%s</tr></table>'
        % (
            _tile("Jobs", str(jobs), "run in order"),
            _tile("OK", "%d / %d" % (st["ok"], jobs), ""),
            _tile("Failed", str(failed), "%d skipped" % st["skipped"] if st["skipped"] else ""),
            _tile("Duration", dur(st["duration_s"]), "%s to %s" % (st["started"][11:16], st["finished"][11:16])),
        )
    )
    rows = []
    for r in st["results"]:
        cell = _code(r["name"], INK, 14) + "<br>" + _code(r["command"][:120], MUTED, 12)
        if r["summary"]:
            cell += '<br><span style="font-size:13px;color:%s">%s</span>' % (INK, esc(r["summary"]))
        if r["detail"] and r["result"] != "OK":
            cell += '<br><span style="font-size:12px;color:%s">%s</span>' % (
                RED if r["result"] == "FAIL" else MUTED,
                esc(r["detail"]),
            )
        rows.append([cell, _pill(r["result"], r["rc"]), dur(r["secs"]) if r["result"] != "SKIPPED" else ""])
    p.append(_section("Jobs", _table(["Job", "", "Time"], rows, right=(2,)), "In the order they ran."))
    tails = [r for r in st["results"] if r["tail"]]
    if tails:
        body = "".join(
            '<p style="margin:14px 0 6px">%s <span style="font-size:13px;color:%s">last %d lines of %s</span></p>'
            '<div style="background:%s;border:1px solid %s;border-radius:8px;padding:10px 12px;font-family:%s;'
            'font-size:12px;line-height:1.5;color:%s;white-space:pre-wrap;overflow-wrap:anywhere">%s</div>'
            % (
                _code(r["name"], INK, 14),
                MUTED,
                len(r["tail"]),
                _code(r["log"], MUTED, 12),
                BG,
                LINE,
                MONO,
                INK,
                esc("\n".join(r["tail"])),
            )
            for r in tails
        )
        p.append(_section("Output", body, "The end of each failed job's output."))
    p.append(
        '<div style="height:22px"></div></div></div>'
        '<p style="margin:16px 4px 0;font-size:12px;color:%s;line-height:1.6">'
        '<span style="color:%s">&#9632;</span> Sent by Tickbox %s on %s &middot; log %s</p></div>'
        % (MUTED, KRAFT, esc(st["tickbox"]), esc(st["host"]), _code(st["log"], MUTED, 12))
    )
    return (
        '<!doctype html><html><head><meta name="color-scheme" content="light"><meta name="supported-color-schemes" '
        'content="light"></head><body style="margin:0;padding:16px 10px;background:%s">%s</body></html>'
        % (BG, "".join(p))
    )


def sample_status(cfg):
    """A made-up run for test-email: one job of each kind."""
    now = dt.datetime.now()
    res = [
        {"name": "certs", "command": "certbot renew --quiet", "result": "OK", "rc": 0, "secs": 4.2},
        {"name": "backup", "command": "/opt/shoebox/shoebox.py run", "result": "OK", "rc": 0, "secs": 312,
         "summary": "Shoebox Backup Report for %s, Size: 0.10 GB, Errors:0" % cfg.label},
        {"name": "geocode", "command": "/srv/app/geocode-retry.sh", "result": "WARN", "rc": 1, "secs": 2,
         "detail": "exit code 1"},
        {"name": "sync", "command": "/usr/local/bin/sync.sh", "result": "FAIL", "rc": "timeout", "secs": 600,
         "detail": "stopped after 10m 00s (timeout)",
         "tail": ["connecting to api.example.com ...", "waiting for response",
                  "tickbox: stopped after 10m 00s (timeout)"]},
        {"name": "prune", "command": "/usr/local/bin/prune.sh", "result": "SKIPPED", "rc": None, "secs": 0,
         "detail": "sync did not finish OK"},
    ]  # fmt: skip
    for r in res:
        r.setdefault("summary", "")
        r.setdefault("detail", "")
        r.setdefault("tail", [])
        r["log"] = os.path.join(cfg.log_dir, "SAMPLE", r["name"] + ".log")
    return {
        "tickbox": VERSION,
        "label": cfg.label,
        "host": socket.getfqdn(),
        "run": now.strftime("%Y-%m-%d-%H%M"),
        "only": [],
        "started": (now - dt.timedelta(minutes=16)).strftime("%F %T"),
        "finished": now.strftime("%F %T"),
        "duration_s": 960,
        "jobs": 5,
        "ok": 2,
        "failed": 1,
        "skipped": 1,
        "warnings": ["geocode failed (exit code 1), allowed by if_failed=warn"],
        "subject": "[test] " + subject(cfg.label, 5, 1),
        "results": res,
        "log": os.path.join(cfg.log_dir, "tickbox.log"),
        "run_dir": "",
    }


# ------------------------------------------------------------------------------------------ commands
def describe(job):
    bits = ["timeout %s" % dur(job.timeout)]
    if job.retries:
        bits.append("%d retries, %s apart" % (job.retries, dur(job.retry_wait)))
    if job.after:
        bits.append("after " + ",".join(job.after))
    if job.if_failed == "warn":
        bits.append("failure = warning")
    if not job.enabled:
        bits.append("DISABLED")
    return ", ".join(bits)


def cmd_list(cfg):
    for n, j in enumerate(cfg.jobs, 1):
        print("%2d. %-20s %s" % (n, j.name, describe(j)))
    return 0


def cmd_check(cfg):
    """Validate the config and show the plan. Runs nothing. Returns the number of problems."""
    problems = 0
    print("Config:  %s (%d jobs, label %s)" % (cfg.path, len(cfg.jobs), cfg.label))
    for w in cfg.warnings:
        print("WARNING  %s" % w)
    for n, j in enumerate(cfg.jobs, 1):
        print("%2d. %-20s %s" % (n, j.name, describe(j)))
        print("    $ %s" % j.command)
        try:
            first = shlex.split(j.command)[0]
        except (ValueError, IndexError):
            first = ""
        path = job_env(j, "check")["PATH"]
        if not os.path.isdir(j.dir):
            print("    PROBLEM: <dir> %s does not exist" % j.dir)
            problems += 1
        if "/" in first:
            p = first if os.path.isabs(first) else os.path.join(j.dir, first)
            if not os.access(p, os.X_OK):
                print("    PROBLEM: %s is not an executable file" % first)
                problems += 1
        elif first and "=" not in first and first not in SH_BUILTINS and not shutil.which(first, path=path):
            print("    PROBLEM: %s is not on the job's PATH (%s)" % (first, path))
            problems += 1
        if j.status_json and not os.path.exists(j.status_json[0]):
            print("    note: %s does not exist yet (fine if the job creates it)" % j.status_json[0])
    d = cfg.log_dir
    while not os.path.exists(d):
        d = os.path.dirname(d)
    if not os.access(d, os.W_OK):
        print("PROBLEM  log_dir %s cannot be written (nearest folder: %s)" % (cfg.log_dir, d))
        problems += 1
    else:
        print("Logs:    %s" % cfg.log_dir)
    if cfg.email_mode == "never":
        print("Email:   off (<email>never</email>)")
    elif cfg.email_ready():
        print(
            "Email:   %s, to %s via %s:%d" % (cfg.email_mode, cfg.email["to"], cfg.email["server"], cfg.email["port"])
        )
    else:
        print(
            "PROBLEM  email is %s but not configured: SMTP_HOST, EMAIL_TO, EMAIL_FROM in %s"
            % (cfg.email_mode, cfg.env_path)
        )
        problems += 1
    print("%d problem%s" % (problems, "" if problems == 1 else "s"))
    return problems


def cmd_test_email(cfg, to=None):
    err = send_email(cfg, sample_status(cfg), to)
    if err:
        print("tickbox: email failed: %s" % err, file=sys.stderr)
        return 1
    print("sample report sent to %s" % (to or cfg.email["to"]))
    return 0


ETC_CONFIG = "/etc/tickbox/jobs.xml"


def default_config():
    if os.environ.get("TICKBOX_CONFIG"):
        return os.environ["TICKBOX_CONFIG"]
    here = os.path.join(HERE, "jobs.xml")
    return here if os.path.exists(here) else ETC_CONFIG


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tickbox.py", description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "-c",
        "--config",
        default=default_config(),
        help="jobs.xml (default: $TICKBOX_CONFIG, else jobs.xml next to tickbox.py, else %s)" % ETC_CONFIG,
    )
    ap.add_argument("--env", help="email settings file (default: <env_file>, else .env next to the config)")
    ap.add_argument("--version", action="version", version="tickbox " + VERSION)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="run the jobs now")
    r.add_argument("--only", metavar="NAMES", help="only these jobs, comma separated (e.g. backup,certs)")
    r.add_argument("--no-email", action="store_true", help="do not send the email this time")
    r.add_argument("--email-to", metavar="ADDR", help="send this run's email here instead of EMAIL_TO")
    sub.add_parser("check", help="validate the config and show the plan; runs nothing")
    sub.add_parser("list", help="the jobs, in order")
    t = sub.add_parser("test-email", help="send a sample report to check the email settings")
    t.add_argument("--email-to", metavar="ADDR")
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 64

    try:
        cfg = Config(args.config, args.env)
        if args.cmd == "list":
            return cmd_list(cfg)
        if args.cmd == "check":
            return min(cmd_check(cfg), 100)
        if args.cmd == "test-email":
            return cmd_test_email(cfg, args.email_to)
        only = [x.strip() for x in (args.only or "").split(",") if x.strip()]
        unknown = [x for x in only if x not in {j.name for j in cfg.jobs}]
        if unknown:
            raise TickboxError("--only: no job called %s (see tickbox.py list)" % ", ".join(unknown))
        os.makedirs(cfg.log_dir, exist_ok=True)
        lock_dir = "/run/lock" if os.access("/run/lock", os.W_OK) else tempfile.gettempdir()
        with open(os.path.join(lock_dir, "tickbox-%s.lock" % cfg.label), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("tickbox: another run for %s is still going, not starting" % cfg.label, file=sys.stderr)
                return 1
            old = os.umask(0o027)
            try:
                return min(Run(cfg, only, args.email_to, args.no_email).execute(), 100)
            finally:
                os.umask(old)
    except TickboxError as e:
        print("tickbox: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
