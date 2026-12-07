"""Tickbox tests: standard library unittest, no network.  python3 -m unittest discover -s tests"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import tickbox  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def write(path, text, mode=0o644):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def read_json(path):
    with open(path) as f:
        return json.load(f)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.logs = os.path.join(self.dir, "logs")
        self.xml = os.path.join(self.dir, "jobs.xml")
        tickbox.KILL_GRACE = 1

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, jobs, extra="<email>never</email>"):
        write(
            self.xml,
            "<tickbox><config><label>TEST_BOX</label><log_dir>%s</log_dir>%s</config>%s</tickbox>"
            % (self.logs, extra, jobs),
        )
        return tickbox.Config(self.xml)

    def run_jobs(self, jobs, **kw):
        cfg = self.config(jobs)
        os.makedirs(cfg.log_dir, exist_ok=True)
        with mock.patch("sys.stdout"):
            failed = tickbox.Run(cfg, **kw).execute()
        st = read_json(os.path.join(self.logs, "status.json"))
        return failed, st, {r["name"]: r for r in st["results"]}


class TestConfig(Base):
    def test_durations(self):
        self.assertEqual(tickbox.parse_duration("90", "x"), 90)
        self.assertEqual(tickbox.parse_duration("10m", "x"), 600)
        self.assertEqual(tickbox.parse_duration("1.5h", "x"), 5400)
        self.assertEqual(tickbox.parse_duration("", "x", 7), 7)
        for bad in ("10 minutes", "0", "-1m", "m"):
            with self.assertRaises(tickbox.TickboxError):
                tickbox.parse_duration(bad, "x")

    def test_defaults(self):
        cfg = self.config('<job name="a"><run>true</run></job>', extra="")
        self.assertEqual(cfg.email_mode, "always")  # owner: on by default, to see what it does
        j = cfg.jobs[0]
        self.assertEqual((j.timeout, j.retries, j.if_failed, j.enabled), (1800, 0, "error", True))  # retries off

    def test_refuses_mistakes(self):
        cases = {
            '<job name="a"><run>true</run><timout>1m</timout></job>': "unknown element <timout>",
            '<job name="a" retries="2"><run>true</run></job>': "unknown attribute retries",
            '<job name="a"><run>true</run></job><job name="a"><run>true</run></job>': "used twice",
            '<job name="b" after="a"><run>true</run></job><job name="a"><run>true</run></job>': "comes before",
            '<job name="a b"><run>true</run></job>': "name=",
            '<job name="a"></job>': "no <run>",
            '<job name="a" if_failed="ignore"><run>true</run></job>': "error or warn",
            '<job name="a"><run>true</run><env name="1X">v</env></job>': "variable name",
            '<job name="a"><run>true</run><smtp_host>x</smtp_host></job>': ".env",
            "": "no <job>",
        }
        for jobs, msg in cases.items():
            with self.subTest(jobs=jobs), self.assertRaises(tickbox.TickboxError) as e:
                self.config(jobs)
            self.assertIn(msg, str(e.exception))

    def test_refuses_config_others_can_change(self):
        self.config('<job name="a"><run>true</run></job>')
        os.chmod(self.xml, 0o666)
        with self.assertRaises(tickbox.TickboxError) as e:
            tickbox.Config(self.xml)
        self.assertIn("chmod go-w", str(e.exception))

    def test_warns_on_readable_env(self):
        write(os.path.join(self.dir, ".env"), "SMTP_HOST=x\nEMAIL_TO=a@b\nEMAIL_FROM=c@d\n", 0o644)
        cfg = self.config('<job name="a"><run>true</run></job>')
        self.assertTrue(any("chmod 600" in w for w in cfg.warnings))
        self.assertTrue(cfg.email_ready())

    def test_example_config_is_valid(self):
        cfg = tickbox.Config(os.path.join(ROOT, "jobs.example.xml"), env_path="/nonexistent", check_perms=False)
        self.assertGreaterEqual(len(cfg.jobs), 3)


class TestRun(Base):
    def test_order_ok_fail_and_keeps_going(self):
        failed, st, r = self.run_jobs(
            '<job name="one"><run>echo first</run></job>'
            '<job name="two"><run>echo oops; exit 3</run></job>'
            '<job name="three"><run>echo third</run></job>'
        )
        self.assertEqual(failed, 1)
        self.assertEqual([x["name"] for x in st["results"]], ["one", "two", "three"])
        self.assertEqual(r["one"]["result"], "OK")
        self.assertEqual((r["two"]["result"], r["two"]["rc"]), ("FAIL", 3))
        self.assertEqual(r["three"]["result"], "OK")
        self.assertIn("oops", r["two"]["tail"])
        self.assertEqual(st["subject"], "Tickbox for TEST_BOX, Jobs: 3, Failed: 1")
        with open(r["one"]["log"]) as f:
            self.assertIn("first", f.read())

    def test_after_skips_when_dependency_failed(self):
        failed, st, r = self.run_jobs(
            '<job name="backup"><run>false</run></job><job name="prune" after="backup"><run>true</run></job>'
        )
        self.assertEqual((failed, r["prune"]["result"], st["skipped"]), (1, "SKIPPED", 1))
        self.assertIn("backup", r["prune"]["detail"])

    def test_disabled_and_warn(self):
        failed, st, r = self.run_jobs(
            '<job name="off" enabled="no"><run>false</run></job>'
            '<job name="soft" if_failed="warn"><run>exit 2</run></job>'
        )
        self.assertEqual(failed, 0)
        self.assertEqual((r["off"]["result"], r["soft"]["result"]), ("SKIPPED", "WARN"))
        self.assertTrue(any("soft failed" in w for w in st["warnings"]))
        self.assertIn("with warnings", tickbox.report_html(st))

    def test_timeout_stops_the_job_and_its_children(self):
        marker = os.path.join(self.dir, "child-survived")
        t0 = time.time()
        failed, st, r = self.run_jobs(
            '<job name="slow"><run>(sleep 3; touch %s) &amp; sleep 30</run><timeout>1s</timeout></job>' % marker
        )
        self.assertLess(time.time() - t0, 10)
        self.assertEqual((failed, r["slow"]["result"], r["slow"]["rc"]), (1, "FAIL", "timeout"))
        time.sleep(3)
        self.assertFalse(os.path.exists(marker), "a child of the timed-out job kept running")
        self.assertIn("TIMED OUT", tickbox.report_html(st))

    def test_retries(self):
        count = os.path.join(self.dir, "count")
        cmd = "echo x >> %s; [ $(wc -l &lt; %s) -ge 3 ]" % (count, count)
        failed, st, r = self.run_jobs(
            '<job name="flaky"><run>%s</run><retries>2</retries><retry_wait>0.1s</retry_wait></job>' % cmd
        )
        self.assertEqual((failed, r["flaky"]["result"], r["flaky"]["attempts"]), (0, "OK", 3))

    def test_job_gets_a_clean_environment(self):
        out = os.path.join(self.dir, "env.txt")
        with mock.patch.dict(os.environ, {"SMTP_PASSWORD": "hunter2", "SOMETHING_ELSE": "x"}):
            self.run_jobs('<job name="e"><run>env &gt; %s</run><env name="MY_VAR">hello</env></job>' % out)
        with open(out) as f:
            env = f.read()
        self.assertNotIn("hunter2", env)
        self.assertNotIn("SOMETHING_ELSE", env)
        self.assertIn("MY_VAR=hello", env)
        self.assertIn("TICKBOX_JOB=e", env)

    def test_status_json_summary(self):
        sj = os.path.join(self.dir, "job-status.json")
        write(sj, "{}")
        os.utime(sj, (time.time() - 3600, time.time() - 3600))
        cmd = """echo '{"subject": "Backup OK", "steps": [{"n": 1}]}' > %s""" % sj
        _, _, r = self.run_jobs(
            '<job name="fresh"><run>%s</run><status_json key="subject">%s</status_json></job>'
            '<job name="nested"><run>true</run><status_json key="steps.0.n">%s</status_json></job>' % (cmd, sj, sj)
        )
        self.assertEqual(r["fresh"]["summary"], "Backup OK")
        self.assertEqual(r["nested"]["summary"], "1")

    def test_status_json_stale_is_flagged(self):
        sj = os.path.join(self.dir, "old.json")
        write(sj, '{"subject": "from last week"}')
        os.utime(sj, (time.time() - 3600, time.time() - 3600))
        _, _, r = self.run_jobs('<job name="j"><run>false</run><status_json key="subject">%s</status_json></job>' % sj)
        self.assertIn("not updated", r["j"]["summary"])

    def test_only(self):
        failed, st, r = self.run_jobs(
            '<job name="a"><run>true</run></job><job name="b"><run>false</run></job>', only=["a"]
        )
        self.assertEqual((failed, list(r), st["only"]), (0, ["a"], ["a"]))

    def test_prunes_old_run_logs(self):
        old = os.path.join(self.logs, "2020-01-01-0000")
        keep = os.path.join(self.logs, "notes")
        os.makedirs(old)
        os.makedirs(keep)
        self.run_jobs('<job name="a"><run>true</run></job>')
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(keep))

    def test_email_modes(self):
        cfg = self.config('<job name="a"><run>true</run></job>', extra="<email>on_failure</email>")
        os.makedirs(cfg.log_dir)
        with mock.patch("tickbox.send_email") as send, mock.patch("sys.stdout"):
            tickbox.Run(cfg).execute()
            self.assertFalse(send.called)  # nothing failed
            cfg.email_mode = "always"
            send.return_value = None
            tickbox.Run(cfg).execute()
            self.assertTrue(send.called)

    def test_cli_exit_code_and_lock(self):
        self.config('<job name="a"><run>exit 1</run></job><job name="b"><run>exit 1</run></job>')
        with mock.patch("sys.stdout"):
            self.assertEqual(tickbox.main(["-c", self.xml, "run"]), 2)
            self.assertEqual(tickbox.main(["-c", self.xml, "list"]), 0)
            self.assertEqual(tickbox.main(["-c", self.xml, "run", "--only", "nope"]), 1)


class TestReport(Base):
    def test_sample_report_renders(self):
        cfg = self.config('<job name="a"><run>true</run></job>')
        st = tickbox.sample_status(cfg)
        page = tickbox.report_html(st)
        self.assertIn("1 job failed", page)
        self.assertIn("TIMED OUT", page)
        self.assertIn("SKIPPED", page)
        self.assertIn("Tickbox", page)
        text = tickbox.report_text(st)
        self.assertIn("connecting to api", text)
        self.assertTrue(st["subject"].startswith("[test] Tickbox for TEST_BOX"))

    def test_check_finds_missing_command(self):
        self.config('<job name="a"><run>definitely-not-a-command-xyz --go</run></job>')
        with mock.patch("sys.stdout"):
            self.assertGreaterEqual(tickbox.main(["-c", self.xml, "check"]), 1)

    def test_script_runs(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tickbox.py"), "--version"], capture_output=True)
        self.assertIn(tickbox.VERSION, out.stdout.decode())


if __name__ == "__main__":
    unittest.main()
