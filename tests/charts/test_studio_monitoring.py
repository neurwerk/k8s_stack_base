"""Only the opted-in Studio API may query the internal Prometheus service."""

import json
import unittest

from helm import documents, render, resource


class StudioMonitoringTests(unittest.TestCase):
    def test_scoped_prometheus_access(self):
        servers = {
            "metal": {"name": "Host $(DISPLAY)", "kind": "physical", "gpu": True, "power": True},
            "guest": {"name": "VM", "kind": "vm", "host": "metal", "node": True},
        }
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                settings = {"enabled": enabled, "servers": servers,
                            "electricity": {"currency": "EUR", "pricePerKwh": 0.25}}
                rendered = render("studio/api", {"frontendStudio": {"api": {"monitoring": settings}}},
                                  namespace="frontend-studio")
                pod = resource(rendered, "Deployment")["spec"]["template"]
                env = [(c["name"], e["valueFrom"]["configMapKeyRef"])
                       for c in pod["spec"]["containers"] + pod["spec"].get("initContainers", [])
                       for e in c.get("env", []) if e["name"] == "K8S_STUDIO_MONITORING"]
                rules = [(d["spec"]["podSelector"]["matchLabels"], r)
                         for d in documents(rendered) if d["kind"] == "NetworkPolicy"
                         for r in d["spec"].get("egress", [])
                         if any(p["port"] == 9090 for p in r.get("ports", []))]
                if not enabled:
                    self.assertEqual((env, rules), ([], []))
                    self.assertNotIn("frontend-studio-monitoring", rendered.stdout)
                    continue
                self.assertIn("checksum/monitoring", pod["metadata"]["annotations"])
                self.assertEqual(env, [("catalog-test-api", {
                    "name": "frontend-studio-monitoring", "key": "monitoring.json",
                })])
                config = resource(rendered, "ConfigMap", "frontend-studio-monitoring")
                monitoring = render("kube-prometheus-stack", namespace="monitor-kube-prometheus-stack",
                                    release="monitor-kube-prometheus-stack", value_files=())
                service = resource(monitoring, "Service", "monitor-kube-prometheus-st-prometheus")
                name, namespace = service["metadata"]["name"], service["metadata"]["namespace"]
                self.assertEqual(json.loads(config["data"]["monitoring.json"]), {
                    "url": f"http://{name}.{namespace}.svc.cluster.local:9090",
                    "servers": servers, "electricity": {"currency": "EUR", "price_per_kwh": 0.25},
                })
                self.assertEqual(len(rules), 1)
                selector, rule = rules[0]
                self.assertEqual(selector["app.kubernetes.io/name"], "studio-api")
                self.assertTrue(selector.items() <= pod["metadata"]["labels"].items())
                self.assertEqual(rule, {
                    "ports": [{"port": 9090, "protocol": "TCP"}],
                    "to": [{
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
                        "podSelector": {"matchLabels": service["spec"]["selector"]},
                    }],
                })

    def test_invalid_meter_and_parent_rejected(self):
        for machine in ({"kind": "vm", "power": True}, {"kind": "vm", "host": "missing"}):
            settings = {"enabled": True, "servers": {"guest": {"name": "VM", **machine}}}
            result = render("studio/api", {"frontendStudio": {"api": {"monitoring": settings}}}, check=False)
            self.assertNotEqual(result.returncode, 0)
