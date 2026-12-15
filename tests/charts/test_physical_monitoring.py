"""Verify that each external scrape uses only its own trusted credentials."""

import unittest

from helm import documents, render

NAMESPACE = "monitor-kube-prometheus-stack"


def monitoring(hosts):
    result = render("kube-prometheus-stack",
                    {"monitorKubePrometheusStack": {"physicalHosts": hosts}},
                    release=NAMESPACE, namespace=NAMESPACE, value_files=())
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in documents(result)}


class PhysicalMonitoringTests(unittest.TestCase):
    def test_delivery_precedes_scraping(self):
        for hosts in ({}, {"first": {"address": "10.1.2.3"}}):
            resources = monitoring(hosts)
            self.assertFalse(any(kind == "ScrapeConfig" for kind, _ in resources))
            self.assertEqual(("ExternalSecret", "studio-monitoring-first") in resources, bool(hosts))

    def test_isolated_static_targets_and_kubernetes_exporter(self):
        hosts = {
            "first": {"address": "10.1.2.3", "scrape": True, "chassisTextfileAverageSeconds": 300},
            "second": {"address": "10.1.2.4", "port": 9101, "scrape": True},
        }
        resources = monitoring(hosts)
        selector = resources["Prometheus", "monitor-kube-prometheus-st"]["spec"]["scrapeConfigSelector"]
        node = resources["ServiceMonitor", f"{NAMESPACE}-prometheus-node-exporter"]
        self.assertNotIn("studio_server", str(node["spec"]))
        for server, values in hosts.items():
            name = f"studio-monitoring-{server}"
            scrape = resources["ScrapeConfig", name]
            self.assertTrue(selector["matchLabels"].items() <= scrape["metadata"]["labels"].items())
            spec = scrape["spec"]
            self.assertEqual(spec["jobName"], "studio-physical-hosts")
            self.assertEqual(spec["staticConfigs"], [{
                "targets": [f"{values['address']}:{values.get('port', 9100)}"],
                "labels": {"studio_server": server, "studio_server_type": "physical"},
            }])
            self.assertEqual(spec["scheme"].lower(), "https")
            self.assertFalse(spec["tlsConfig"]["insecureSkipVerify"])
            self.assertNotIn("serverName", spec["tlsConfig"])
            delivery = resources["ExternalSecret", name]["spec"]
            remote = {field["secretKey"]: field["remoteRef"] for field in delivery["data"]}
            self.assertEqual(delivery["target"]["name"], name)
            for ref, key, field in (
                (spec["basicAuth"]["username"], "username", "username"),
                (spec["basicAuth"]["password"], "password", "password"),
                (spec["tlsConfig"]["ca"]["secret"], "server.crt", "serverCertificate"),
            ):
                self.assertEqual(ref, {"name": name, "key": key})
                self.assertEqual(remote[key], {
                    "key": f"{NAMESPACE}/physical-hosts/{server}", "property": field,
                })
            labels = {r["targetLabel"]: r["replacement"] for r in spec.get("metricRelabelings", [])}
            self.assertEqual(labels, {
                "studio_power_source": "chassis_textfile", "studio_power_average_seconds": "300",
            } if server == "first" else {})
