"""On-demand backups must not schedule themselves or widen database access."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helm import documents, render, resource


class PostgresBackupTests(unittest.TestCase):
    def test_disabled_creates_nothing(self):
        self.assertEqual(documents(render("postgres/backup")), [])

    def test_enabled_requires_public_recipient(self):
        result = render(
            "postgres/backup",
            {"postgresBackup": {"enabled": True, "storageClassName": "synthetic"}},
            namespace="infra-postgres-auth",
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("postgresBackup.recipientConfigMap", result.stderr)

    def test_server_scoped_manual_backup(self):
        for server, port in (("auth", 5432), ("operations", 9712)):
            with self.subTest(server=server):
                native = f"example.invalid/postgres:18@sha256:{'a' * 64}"
                tooling = f"example.invalid/tooling:1.0.0@sha256:{'b' * 64}"
                result = render(
                    "postgres/backup",
                    {"postgresBackup": {
                        "enabled": True,
                        "server": server,
                        "nativeImages": {server: native},
                        "toolingImage": tooling,
                        "recipientConfigMap": "backup-recipient",
                        "storageClassName": "synthetic",
                    }},
                    namespace=f"infra-postgres-{server}",
                )
                cron = resource(result, "CronJob")
                self.assertTrue(cron["spec"]["suspend"])
                pod = cron["spec"]["jobTemplate"]["spec"]["template"]
                self.assertFalse(pod["spec"]["automountServiceAccountToken"])
                (stage,) = pod["spec"]["initContainers"]
                containers = {c["name"]: c for c in pod["spec"]["containers"]}
                self.assertEqual(set(containers), {"dump", "collect"})
                dump, collect = containers["dump"], containers["collect"]
                self.assertEqual(stage["image"], tooling)
                self.assertEqual(stage["command"], ["postgres-backup", "stage"])
                self.assertEqual(dump["image"], native)
                self.assertEqual(dump["command"], ["/bin/bash", "/runtime/backup.sh"])
                self.assertEqual(collect["image"], tooling)
                self.assertEqual(collect["command"], ["postgres-backup", "collect"])
                self.assertEqual(collect["args"][:2], ["--server", server])
                volumes = {v["name"]: v for v in pod["spec"]["volumes"]}
                self.assertEqual(volumes["runtime"]["emptyDir"]["medium"], "Memory")
                self.assertEqual(volumes["recipient"]["configMap"], {
                    "name": "backup-recipient",
                    "items": [{"key": "certificate.pem", "path": "certificate.pem"}],
                })
                runtime = {"name": "runtime", "mountPath": "/runtime"}
                self.assertEqual(stage["volumeMounts"], [runtime])
                self.assertIn(runtime, dump["volumeMounts"])
                self.assertNotIn("backups", {m["name"] for m in dump["volumeMounts"]})
                saved = {"name": "backups", "mountPath": "/backups", "subPath": "encrypted-v1"}
                self.assertCountEqual(collect["volumeMounts"], [
                    runtime, saved,
                    {"name": "recipient", "subPath": "certificate.pem",
                     "mountPath": "/recipient/certificate.pem", "readOnly": True},
                ])
                name = f"postgres-{server}-backup"
                ingress = resource(result, "NetworkPolicy", f"{name}-database")["spec"]
                self.assertEqual(ingress["ingress"][0]["ports"][0]["port"], port)
                self.assertEqual(
                    ingress["ingress"][0]["from"][0]["podSelector"]["matchLabels"],
                    pod["metadata"]["labels"],
                )
                download = resource(result, "Deployment")["spec"]["template"]["spec"]
                self.assertFalse(download["automountServiceAccountToken"])
                (reader,) = download["containers"]
                self.assertEqual(reader["command"], ["postgres-backup", "serve"])
                self.assertEqual(reader["volumeMounts"], [{**saved, "readOnly": True}])
                for container in (stage, collect, reader):
                    self.assertNotIn("envFrom", container)
                    self.assertFalse(any("valueFrom" in e for e in container.get("env", [])))
                pvc = resource(result, "PersistentVolumeClaim")
                self.assertEqual(pvc["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
                self.assertFalse(any(d["kind"] in ("Service", "Ingress") for d in documents(result)))
                for command in (
                    ["kubeconform", "-strict", "-summary"],
                    ["kube-linter", "lint", "-"],
                ):
                    checked = subprocess.run(
                        command, input=result.stdout, text=True, capture_output=True,
                    )
                    self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
                old = render("postgres/backup", {"postgresBackup": {
                    "enabled": True,
                    "server": server,
                    "toolingImage": f"example.invalid/tooling:0.20.0@sha256:{'b' * 64}",
                }}, namespace=f"infra-postgres-{server}", check=False)
                self.assertNotEqual(old.returncode, 0)
                self.assertIn("Tooling 0.21.0", old.stderr)

    def test_replication_access_is_opt_in(self):
        for enabled in (False, True):
            values = {"postgresBackup": {"enabled": enabled}}
            auth = resource(render("postgres/auth", values), "ConfigMap")["data"]["pg_hba.conf"]
            rules = [line.split() for line in auth.splitlines() if "replication" in line]
            self.assertEqual(rules, [
                ["hostssl", "replication", "postgres", "0.0.0.0/0", "scram-sha-256"],
                ["hostssl", "replication", "postgres", "::/0", "scram-sha-256"],
            ] if enabled else [])
            operations = resource(render("postgres/operations", values), "ConfigMap")["data"]
            rules = [line.split() for line in operations["backup-pg-hba.conf"].splitlines()
                     if "replication" in line]
            self.assertEqual(rules, [
                ["host", "replication", "documentdb", "0.0.0.0/0", "scram-sha-256"],
                ["host", "replication", "documentdb", "::/0", "scram-sha-256"],
            ] if enabled else [])

    def test_operations_preserves_hba_and_requires_reload(self):
        original = "# upstream configuration\nlocal all all trust\nhost all all 0.0.0.0/0 scram-sha-256\n"
        for enabled in (False, True):
            result = render("postgres/operations", {"postgresBackup": {"enabled": enabled}})
            script = resource(result, "ConfigMap")["data"]["bootstrap-admin.sh"]
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                hba, reloads = root / "pg_hba.conf", root / "reloads"
                hba.write_text(original)
                executable = root / "psql"
                executable.write_text(
                    f"#!{sys.executable}\n"
                    "import os,pathlib,sys\n"
                    "args=' '.join(sys.argv)\n"
                    "if 'SHOW hba_file' in args: print(os.environ['TEST_HBA'])\n"
                    "elif 'pg_reload_conf' in args:\n"
                    " with open(os.environ['TEST_RELOADS'],'a') as f: f.write('reload\\n')\n"
                    " print(os.environ.get('TEST_RELOAD_RESULT','t'))\n"
                    "elif '--command' not in args: sys.stdin.read()\n"
                )
                executable.chmod(0o755)
                payload = root / "bootstrap.sh"
                payload.write_text(script)
                env = {
                    **os.environ,
                    "PATH": f"{directory}:{os.environ['PATH']}",
                    "POSTGRESQL_PORT": "9712",
                    "TEST_HBA": str(hba),
                    "TEST_RELOADS": str(reloads),
                }
                for _ in range(2):
                    subprocess.run(
                        ["/bin/bash", str(payload)], env=env, check=True,
                        capture_output=True, timeout=10,
                    )
                self.assertTrue(hba.read_text().startswith(original))
                if enabled:
                    self.assertEqual(
                        hba.read_text().count('include_if_exists "/opt/neurwerk/backup-pg-hba.conf"'),
                        1,
                    )
                    self.assertEqual(reloads.read_text().splitlines(), ["reload", "reload"])
                    failed = subprocess.run(
                        ["/bin/bash", str(payload)],
                        env={**env, "TEST_RELOAD_RESULT": "f"},
                        capture_output=True, timeout=10,
                    )
                    self.assertNotEqual(failed.returncode, 0)
                else:
                    self.assertEqual(hba.read_text(), original)
                    self.assertFalse(reloads.exists())
