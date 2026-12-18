"""Exercise the archive hook's conflict retry without logging server data."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helm import render, resource


class OpenSearchArchiveTests(unittest.TestCase):
    def test_packaged_hooks_propagate_failure_without_running_legacy_code(self):
        values = {"monitorOpensearchWrapper": {"archive": {"enabled": True}}}
        result = render("opensearch/app", values)
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "opensearch-provision"
            helper.write_text('#!/bin/sh\necho "$@"\nexit 47\n')
            helper.chmod(0o700)
            for name, operation in (
                ("init-opensearch-user-job", "user"),
                ("init-studio-logs-user-job", "user"),
                ("init-archive-job", "archive"),
                ("ca-sync-job", "sync-ca"),
                ("ca-recovery-cron-job", "recover-ca"),
            ):
                with self.subTest(name=name):
                    kind = "CronJob" if operation == "recover-ca" else "Job"
                    job = resource(result, kind, f"monitor-opensearch-{name}")
                    if kind == "CronJob":
                        job = job["spec"]["jobTemplate"]
                    (container,) = job["spec"]["template"]["spec"]["containers"]
                    run = subprocess.run(
                        container["command"], env={"PATH": directory},
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(run.returncode, 47, run.stderr)
                    self.assertEqual(run.stdout.strip(), operation)

    def test_retry_keeps_statuses_but_not_response_content(self):
        archive = {"enabled": True, "repoName": "private-marker-repo"}
        result = render("opensearch/app", {"monitorOpensearchWrapper": {"archive": archive}})
        job = resource(result, "Job", "monitor-opensearch-init-archive-job")
        (container,) = job["spec"]["template"]["spec"]["containers"]
        env = {
            item["name"]: item.get("value", "private-marker-password")
            for item in container["env"]
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "python3").symlink_to(sys.executable)
            (root / "requests.py").write_text("""
from pathlib import Path
from types import SimpleNamespace

def reply(method):
    with Path("calls").open("a") as log:
        print(method, file=log)
    count = len(Path("calls").read_text().splitlines())
    return SimpleNamespace(
        status_code=[200, 201, 409, 403, 200, 200][count - 1],
        text="private-marker-body",
        json=lambda: {"updated_indices": 1, "message": "private-marker-json"},
    )

def get(*args, **kwargs): return reply("health")
def put(url, **kwargs): return reply("register" if "/_snapshot/" in url else "create")
def delete(*args, **kwargs): return reply("delete")
def post(*args, **kwargs): return reply("attach")
""")
            run = subprocess.run(
                container["command"], cwd=root, env={**env, "PATH": directory},
                text=True, capture_output=True, timeout=10,
            )
            output = run.stdout + run.stderr
            self.assertNotIn("private-marker", output)
            self.assertEqual(run.returncode, 0, output)
            self.assertEqual(
                (root / "calls").read_text().splitlines(),
                ["health", "register", "create", "delete", "create", "attach"],
            )
            self.assertIn("HTTP 409", output)
            self.assertIn("HTTP 403", output)
