"""Only the opted-in Studio API may query the internal Prometheus service."""

import json
import unittest

from helm import documents, render, resource


class StudioMonitoringTests(unittest.TestCase):
    def test_scoped_prometheus_access(self):
        servers = {
            "metal": {"name": "Host", "kind": "physical", "gpu": True, "power": True},
            "guest": {"name": "VM", "kind": "vm", "host": "metal", "node": True},
        }
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                settings = {"enabled": enabled, "servers": servers,
                            "electricity": {"currency": "EUR", "pricePerKwh": 0.25}}
                rendered = render("studio/api", {"frontendStudio": {"api": {"monitoring": settings}}},
                                  namespace="frontend-studio")
                pod = resource(rendered, "Deployment")["spec"]["template"]
                env = [(c["name"], json.loads(e["value"]))
                       for c in pod["spec"]["containers"] + pod["spec"].get("initContainers", [])
                       for e in c.get("env", []) if e["name"] == "K8S_STUDIO_MONITORING"]
                rules = [(d["spec"]["podSelector"]["matchLabels"], r)
                         for d in documents(rendered) if d["kind"] == "NetworkPolicy"
                         for r in d["spec"].get("egress", [])
                         if any(p["port"] == 9090 for p in r.get("ports", []))]
                if not enabled:
                    self.assertEqual((env, rules), ([], []))
                    continue
                self.assertEqual(env, [("catalog-test-api", {
                    "url": "http://monitor-kube-prometheus-st-prometheus.monitor-kube-prometheus-stack.svc.cluster.local:9090",
                    "servers": servers, "electricity": {"currency": "EUR", "price_per_kwh": 0.25},
                })])
                self.assertEqual(len(rules), 1)
                selector, rule = rules[0]
                self.assertEqual(selector["app.kubernetes.io/name"], "studio-api")
                self.assertTrue(selector.items() <= pod["metadata"]["labels"].items())
                self.assertEqual(rule, {
                    "ports": [{"port": 9090, "protocol": "TCP"}],
                    "to": [{
                        "namespaceSelector": {"matchLabels": {
                            "kubernetes.io/metadata.name": "monitor-kube-prometheus-stack"}},
                        "podSelector": {"matchLabels": {
                            "app.kubernetes.io/name": "prometheus", "prometheus": "monitor-kube-prometheus-st"}},
                    }],
                })

    def test_invalid_meter_and_parent_rejected(self):
        for machine in ({"kind": "vm", "power": True}, {"kind": "vm", "host": "missing"}):
            settings = {"enabled": True, "servers": {"guest": {"name": "VM", **machine}}}
            result = render("studio/api", {"frontendStudio": {"api": {"monitoring": settings}}}, check=False)
            self.assertNotEqual(result.returncode, 0)
