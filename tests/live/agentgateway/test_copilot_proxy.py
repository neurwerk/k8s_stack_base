"""Exercise the rendered TCP filter and read policies with the pinned proxy and local services."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helm import documents, env_value, render, resource
from test_accounting import port
from test_admission import transformations
from test_streaming import HEADER, SHA256


def inspection_tls(directory):
    root = Path(directory) / "ca.crt"
    key = Path(directory) / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-keyout", str(key), "-out", str(root), "-days", "1",
                    "-subj", "/CN=Local Copilot fixture", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign"], check=True, capture_output=True)
    return ssl.create_default_context(cafile=str(root)), {"mode": "dynamicCa", "cert": str(root), "key": str(key)}


def listener_policies(rendered, host, bridge):
    section = host.replace(".", "-")
    pre = resource(rendered, "AgentgatewayPolicy", f"ai-admission-copilot-{section}")["spec"]["traffic"]
    auth = pre["extAuth"]["conditional"][0]["policy"]["http"]
    return {
        "extAuthz": {"host": bridge, "includeRequestHeaders": auth["allowedRequestHeaders"],
                     "protocol": {"http": {"path": auth["path"], "addRequestHeaders": auth["addRequestHeaders"],
                                           "metadata": auth["responseMetadata"], "includeResponseHeaders": []}}},
        "authorization": {"rules": pre["authorization"]["policy"]["matchExpressions"]},
        "transformations": transformations(pre["transformation"]),
    }


class CopilotProxyTest(unittest.TestCase):
    def test_scoped_host_port_and_trusted_catalog_origin(self):
        private = {"enabled": True, "hostname": "private.example.test", "hostIP": "100.64.0.8",
                   "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": ["api.githubcopilot.com"]}
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": private}}
        self.assertFalse(any(d["metadata"]["name"] == "copilot-forward-proxy" for d in documents(render("agentgateway"))))
        rendered = render("agentgateway", values)
        params = resource(rendered, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]
        self.assertEqual(params["service"]["spec"]["type"], "ClusterIP")
        pod = params["deployment"]["spec"]["template"]["spec"]
        self.assertFalse(pod.get("hostNetwork"))
        self.assertEqual(pod["containers"][0]["ports"], [{
            "name": "listener-3128", "protocol": "TCP", "containerPort": 3128, "hostPort": 3128, "hostIP": private["hostIP"],
        }])
        catalog = json.loads(resource(rendered, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
        routes = [(group, route["url"]) for group in ("self-hosted-api-providers", "external-api-providers",
                 "external-subscription-providers", "mcp-servers") for entry in catalog[group]
                 for route in entry["routes"] if route["id"] == "copilot-forward-proxy"]
        self.assertEqual(routes, [("external-subscription-providers", "http://private.example.test:3128")])
        self.assertEqual(env_value(render("studio/api", values), "STUDIO_COPILOT_PROXY_HOSTNAME"), private["hostname"])
        for field, invalid in [("hostIP", "0.0.0.0"), ("allowedSourceCIDRs", ["100.64.0.0/10"]),
                               ("hostname", "127.0.0.1"), ("hostname", "localhost.example.test")]:
            with self.subTest(field=field):
                rejected = {"aiGateway": {**values["aiGateway"], "copilotProxy": {**private, field: invalid}}}
                self.assertNotEqual(render("agentgateway", rejected, check=False).returncode, 0)
                if field == "hostname":
                    self.assertNotEqual(render("studio/api", rejected, check=False).returncode, 0)

    def test_control_reads_require_both_credentials_and_an_allowed_source(self):
        binary = Path(os.environ["AGENTGATEWAY_BIN"]).resolve()
        self.assertEqual(hashlib.sha256(binary.read_bytes()).hexdigest(), SHA256)
        hostname = "api.githubcopilot.com"
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": {
            "enabled": True, "hostname": "private.example.test", "hostIP": "100.64.0.8",
            "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": [hostname],
        }}}
        rendered = render("agentgateway", values)
        config = resource(rendered, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]["rawConfig"]
        gateway = resource(rendered, "Gateway", "copilot-forward-proxy")
        self.assertEqual({l.get("hostname") for l in gateway["spec"]["listeners"]}, {None, hostname, "api.github.com"})
        self.assertEqual(gateway["metadata"]["annotations"]["agentgateway.dev/internal-ports"], "443,3129")

        calls = []
        test_identity = {
            "contract_version": 1, "principal_id": "test-user", "credential_id": "test-key",
            "credential_kind": "personal", "permissions": ["llm:invoke"], "account_email": None,
        }

        class LocalService(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/validate/proxy":
                    valid = self.headers.get("proxy-authorization") == "Basic dGVzdDp0ZXN0"
                    self.send_response(200 if valid else 403)
                    self.send_header(HEADER, json.dumps(test_identity))
                    self.send_header("x-request-id", "test-request")
                else:
                    calls.append((self.path, self.headers.get("authorization"),
                                  self.headers.get("proxy-authorization"), self.headers.get("x-agent-task-id")))
                    self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), LocalService) as service:
            threading.Thread(target=service.serve_forever, daemon=True).start()
            self.addCleanup(service.shutdown)
            backend = f"127.0.0.1:{service.server_port}"
            ingress, tunnel = port(), port()
            config["config"].update(enableIpv6=False, adminAddr="off", statsAddr="off", readinessAddr="off", workerThreads=1)
            outer = next(l for l in gateway["spec"]["listeners"] if l["name"] == "ingress")
            self.assertEqual((outer["port"], outer["protocol"]), (3128, "TCP"))
            route = resource(rendered, "TCPRoute", "copilot-connect")["spec"]
            self.assertEqual(route["parentRefs"], [{"name": "copilot-forward-proxy", "sectionName": "ingress"}])
            ref, = route["rules"][0]["backendRefs"]
            upstream = resource(rendered, ref["kind"], ref["name"])["spec"]["static"]
            self.assertEqual(upstream, {"host": "127.0.0.1", "port": 3129})
            config["gateways"]["ingress"] = {"port": ingress, "bindAddress": "127.0.0.1", "protocol": outer["protocol"]}
            config["tcpRoutes"] = [{"gateways": "ingress", "backends": [{"host": f"{upstream['host']}:{tunnel}"}]}]
            rules = config["frontendPolicies"]["networkAuthorization"]["rules"]
            rules[0] = rules[0].replace("100.64.0.9/32", "127.0.0.2/32").replace("== 3128", f"== {ingress}")
            # Standalone fixture: substitute the controller's port-targeted CONNECT
            # policy with a CONNECT bind; use an ephemeral inspection CA on internal 443.
            del config["gateways"]["tunnel"]
            inner = {"port": 443, "mode": "internal", "protocol": "TLS", "listeners": []}
            config["binds"] = [{"port": tunnel, "tunnelProtocol": "connect", "listeners": []}, inner]
            for host in (hostname, "api.github.com"):
                section = host.replace(".", "-")
                read = resource(rendered, "AgentgatewayPolicy", f"copilot-read-{section}")["spec"]["traffic"]
                target = resource(rendered, "AgentgatewayBackend", f"copilot-read-{section}")["spec"]["policies"]
                inner["listeners"].append({
                    "protocol": "HTTPS", "hostname": host, "policies": listener_policies(rendered, host, backend),
                    "routes": [{"policies": {"authorization": {"rules": read["authorization"]["policy"]["matchExpressions"]}},
                                "backends": [{"host": backend, "policies": {
                                    "authorization": {"rules": target["authorization"]["policy"]["matchExpressions"]},
                                    "transformations": transformations(target["transformation"]),
                                }}]}],
                })
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/tmp/opencode")) as directory:
                tls, tls_config = inspection_tls(directory)
                for listener in inner["listeners"]:
                    listener["tls"] = tls_config
                path = Path(directory) / "config.json"
                path.write_text(json.dumps(config))
                log = Path(directory) / "log"
                with log.open("w") as stream:
                    proc = subprocess.Popen([binary, "-f", path], stdout=stream, stderr=stream,
                                            env={"HOME": directory, "PATH": os.defpath})
                    try:
                        for _ in range(100):
                            self.assertIsNone(proc.poll(), log.read_text())
                            try:
                                with socket.create_connection(("127.0.0.1", ingress), timeout=0.1):
                                    break
                            except OSError:
                                time.sleep(0.05)
                        for host, route, credential, status in [
                            (hostname, "/models", "Bearer tid=test;exp=1:sig", 200),
                            ("api.github.com", "/copilot_internal/v2/token", "token test", 200),
                            ("api.github.com", "/copilot_internal/user", "token test", 200),
                            (hostname, "/models/session/intent", "Bearer test", 403),
                            (hostname, "/models?prompt=test", "Bearer test", 403),
                            (hostname, "/agents/github-code-review", "Bearer test", 403),
                            (hostname, "/v1/models", "Bearer test", 403),
                            ("api.github.com", "/copilot_internal/user", "Bearer wrong", 403),
                        ]:
                            with self.subTest(host=host, path=route):
                                calls.clear()
                                conn = http.client.HTTPSConnection("127.0.0.1", ingress, timeout=3, context=tls, source_address=("127.0.0.2", 0))
                                conn.set_tunnel(host, 443, headers={"Proxy-Authorization": "Basic dGVzdDp0ZXN0"})
                                try:
                                    conn.request("GET", route, headers={"Host": host, "Authorization": credential,
                                                                       "X-Agent-Task-Id": "fixture",
                                                                       "OpenAI-Intent": "model-access"})
                                    response = conn.getresponse()
                                    self.assertEqual(response.status, status, log.read_text())
                                    response.read()
                                finally:
                                    conn.close()
                                self.assertEqual(calls, [(route, credential, None, None)] if status == 200 else [])
                        for source, proxy_key, body in [("127.0.0.3", True, None), ("127.0.0.2", False, None),
                                                        ("127.0.0.2", True, b"not a discovery request"),
                                                        ("127.0.0.2", True, iter([b"nonempty chunk"]))]:
                            with self.subTest(source=source, key=proxy_key, body=bool(body)):
                                calls.clear()
                                if source != "127.0.0.2":
                                    # HTTPConnection.connect() stops at the CONNECT response;
                                    # an inner TLS failure cannot satisfy this denial.
                                    conn = http.client.HTTPConnection("127.0.0.1", ingress, timeout=3, source_address=(source, 0))
                                else:
                                    conn = http.client.HTTPSConnection("127.0.0.1", ingress, timeout=3, context=tls, source_address=(source, 0))
                                conn.set_tunnel(hostname, 443, headers={"Proxy-Authorization": "Basic dGVzdDp0ZXN0"} if proxy_key else {})
                                try:
                                    if source != "127.0.0.2":
                                        with self.assertRaises((ConnectionError, http.client.RemoteDisconnected)):
                                            conn.connect()
                                    else:
                                        conn.request("GET", "/models", body=body, headers={"Host": hostname, "Authorization": "Bearer test"})
                                        self.assertEqual(conn.getresponse().status, 403)
                                finally:
                                    conn.close()
                                self.assertEqual(calls, [])
                        # The isolated data plane has no shared API listener or public
                        # inspection bindings. Neither target can reach the upstream.
                        for host, target_port in [("unconfigured.example.test", 443), (hostname, 8080)]:
                            with self.subTest(host=host, port=target_port):
                                calls.clear()
                                conn = http.client.HTTPSConnection("127.0.0.1", ingress, timeout=3, context=tls,
                                                                   source_address=("127.0.0.2", 0))
                                conn.set_tunnel(host, target_port, headers={"Proxy-Authorization": "Basic dGVzdDp0ZXN0"})
                                try:
                                    with self.assertRaises((OSError, http.client.HTTPException)):
                                        conn.request("GET", "/models", headers={"Authorization": "Bearer test"})
                                        conn.getresponse()
                                finally:
                                    conn.close()
                                self.assertEqual(calls, [])
                    finally:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
