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

from helm import LINT_VALUES, documents, render, resource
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
    def test_chat_binding_renders_only_native_caller_authentication(self):
        host = "api.githubcopilot.com"
        values = Path(__file__).parent / "controller/chat-values.yaml"
        rendered = render("agentgateway", value_files=(LINT_VALUES, values))
        route = resource(rendered, "HTTPRoute", "ai-copilot-chat-copilot")["spec"]
        self.assertEqual(route["hostnames"], [host])
        self.assertEqual(route["parentRefs"], [{"name": "copilot-forward-proxy", "sectionName": host.replace(".", "-")}])
        public, = [d["spec"] for d in documents(rendered) if d["kind"] == "AgentgatewayModel"
                   and d["metadata"]["name"].startswith("ai-copilot-chat-") and d["spec"]["visibility"] == "Public"]
        self.assertEqual(public["match"]["model"], "gpt-5-mini")
        target, = public["virtualModel"]["conditional"]["targets"]
        internal = resource(rendered, "AgentgatewayModel", target["modelRef"]["name"])["spec"]
        self.assertEqual((internal["provider"], internal["baseURL"]), ("Copilot", f"https://{host}"))
        self.assertEqual(internal["policies"]["auth"], {"passthrough": {}})
        self.assertNotIn("custom", internal)

    def test_scoped_host_port_and_trusted_catalog_origin(self):
        private = {"enabled": True, "hostname": "private.example.test", "nodeName": "fixture-node", "hostIP": "100.64.0.8",
                   "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": ["api.githubcopilot.com"]}
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": private}}
        self.assertFalse(any(d["metadata"]["name"] == "copilot-forward-proxy" for d in documents(render("agentgateway"))))
        rendered = render("agentgateway", values)
        params = resource(rendered, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]
        self.assertEqual(params["service"]["spec"]["type"], "ClusterIP")
        pod = params["deployment"]["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], {"kubernetes.io/hostname": "fixture-node"})
        self.assertFalse(pod.get("hostNetwork"))
        self.assertEqual(pod["containers"][0]["ports"], [{
            "name": "listener-3128", "protocol": "TCP", "containerPort": 3128, "hostPort": 3128, "hostIP": private["hostIP"],
        }])
        catalog = json.loads(resource(rendered, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
        routes = [(group, route["url"]) for group in ("self-hosted-api-providers", "external-api-providers",
                 "external-subscription-providers", "mcp-servers") for entry in catalog[group]
                 for route in entry["routes"] if route["id"] == "copilot-forward-proxy"]
        self.assertEqual(routes, [("external-subscription-providers", "http://private.example.test:3128")])
        for field, invalid in [("hostIP", "0.0.0.0"), ("hostIP", "192.168.1.1"), ("nodeName", ""),
                               ("nodeName", "bad/node"), ("allowedSourceCIDRs", ["10.0.0.1/32"]),
                               ("allowedSourceCIDRs", ["100.64.0.0/10"]), ("allowedSourceCIDRs", ["100.64.0.8/32"]),
                               ("hostname", "127.0.0.1"), ("hostname", "localhost.example.test")]:
            with self.subTest(field=field):
                rejected = {"aiGateway": {**values["aiGateway"], "copilotProxy": {**private, field: invalid}}}
                self.assertNotEqual(render("agentgateway", rejected, check=False).returncode, 0)

    def test_private_lan_binds_one_address_and_enforces_exact_peers(self):
        host = "172.16.4.20"
        peers = ["10.1.2.3/32", "192.168.4.21/32"]
        private = {"enabled": True, "networkMode": "private-lan", "hostname": "private.example.test",
                   "nodeName": "fixture-node", "hostIP": host, "allowedSourceCIDRs": peers,
                   "inferenceHosts": ["api.githubcopilot.com"]}
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": private}}
        rendered = render("agentgateway", values)
        name = "copilot-forward-proxy"
        params = resource(rendered, "AgentgatewayParameters", name)["spec"]
        pod = params["deployment"]["spec"]["template"]["spec"]
        self.assertEqual(pod["containers"][0]["ports"], [{
            "name": "listener-3128", "protocol": "TCP", "containerPort": 3128, "hostPort": 3128, "hostIP": host,
        }])
        sources = json.dumps(peers, separators=(",", ":"))
        self.assertEqual(params["rawConfig"]["frontendPolicies"]["networkAuthorization"]["rules"], [
            f"(destination.port == 3128 && {sources}.exists(c, cidr(c).containsIP(source.rawAddress))) || "
            '(destination.port == 443 && cidr("127.0.0.1/32").containsIP(source.rawAddress))',
        ])
        self.assertEqual(resource(rendered, "NetworkPolicy", name)["spec"]["ingress"], [{
            "ports": [{"port": 3128, "protocol": "TCP"}], "from": [{"ipBlock": {"cidr": peer}} for peer in peers],
        }])
        for invalid in ([f"{host}/32"], ["10.1.2.0/24"], [*peers, "100.64.1.1/32"]):
            with self.subTest(peers=invalid):
                rejected = {"aiGateway": {**values["aiGateway"], "copilotProxy": {**private, "allowedSourceCIDRs": invalid}}}
                self.assertNotEqual(render("agentgateway", rejected, check=False).returncode, 0)

    def test_office_subnet_requires_only_the_local_canonical_prefix(self):
        private = {"enabled": True, "networkMode": "office-subnet", "hostname": "private.example.test",
                   "nodeName": "fixture-node", "hostIP": "10.42.7.19", "allowedSourceCIDRs": ["10.42.4.0/22"],
                   "inferenceHosts": ["api.githubcopilot.com"]}
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": private}}
        rendered = render("agentgateway", values)
        name = "copilot-forward-proxy"
        params = resource(rendered, "AgentgatewayParameters", name)["spec"]
        pod = params["deployment"]["spec"]["template"]["spec"]
        self.assertEqual(pod["containers"][0]["ports"], [{
            "name": "listener-3128", "protocol": "TCP", "containerPort": 3128, "hostPort": 3128, "hostIP": "10.42.7.19",
        }])
        self.assertEqual(params["rawConfig"]["frontendPolicies"]["networkAuthorization"]["rules"], [
            '(destination.port == 3128 && ["10.42.4.0/22"].exists(c, cidr(c).containsIP(source.rawAddress))) || '
            '(destination.port == 443 && cidr("127.0.0.1/32").containsIP(source.rawAddress))',
        ])
        self.assertEqual(resource(rendered, "NetworkPolicy", name)["spec"]["ingress"], [{
            "ports": [{"port": 3128, "protocol": "TCP"}], "from": [{"ipBlock": {"cidr": "10.42.4.0/22"}}],
        }])
        for invalid in ([], ["0.0.0.0/0"], ["10.42.0.0/21"], ["10.42.8.0/22"], ["10.42.7.0/22"],
                        ["10.42.4.0/22", "10.42.8.1/32"]):
            with self.subTest(sources=invalid):
                rejected = {"aiGateway": {**values["aiGateway"], "copilotProxy": {**private, "allowedSourceCIDRs": invalid}}}
                self.assertNotEqual(render("agentgateway", rejected, check=False).returncode, 0)

    def test_control_reads_require_both_credentials_and_an_allowed_source(self):
        binary = Path(os.environ["AGENTGATEWAY_BIN"]).resolve()
        self.assertEqual(hashlib.sha256(binary.read_bytes()).hexdigest(), SHA256)
        hostname = "api.githubcopilot.com"
        business = "api.business.githubcopilot.com"
        values = {"aiGateway": {"proxy": {"signerSecretName": "test-signer"}, "copilotProxy": {
            "enabled": True, "hostname": "private.example.test", "nodeName": "fixture-node", "hostIP": "100.64.0.8",
            "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": [hostname, business],
        }}}
        rendered = render("agentgateway", values)
        params = resource(rendered, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]
        config = params["rawConfig"]
        gateway = resource(rendered, "Gateway", "copilot-forward-proxy")
        self.assertEqual({l.get("hostname") for l in gateway["spec"]["listeners"]}, {None, hostname, business, "api.github.com"})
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
                    calls.append((self.path, [(k.lower(), v) for k, v in self.headers.items()]))
                    self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), LocalService) as service:
            threading.Thread(target=service.serve_forever, daemon=True).start()
            self.addCleanup(service.shutdown)
            backend = f"127.0.0.1:{service.server_port}"
            ingress, tunnel = port(), port()
            config["config"].update(enableIpv6=False, adminAddr="off", statsAddr="off", readinessAddr="off", workerThreads=1)
            config["config"]["logging"] = {"format": params["logging"]["format"]}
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
            for host in (hostname, business, "api.github.com"):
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
                                            env={"HOME": directory, "PATH": os.defpath, "RUST_LOG": params["logging"]["level"]})
                    try:
                        for _ in range(100):
                            self.assertIsNone(proc.poll(), "gateway stopped")
                            try:
                                with socket.create_connection(("127.0.0.1", ingress), timeout=0.1):
                                    break
                            except OSError:
                                time.sleep(0.05)
                        for host, route, credential, status in [
                            (hostname, "/models", "Bearer tid=upstream-marker;exp=1:sig", 200),
                            (business, "/meta", "Bearer upstream-marker", 200),
                            (business, "/meta?context=denied", "Bearer denied-marker", 403),
                            (business, "/meta/extra", "Bearer denied-marker", 403),
                            ("api.github.com", "/meta", "token denied-marker", 403),
                            ("api.github.com", "/copilot_internal/v2/token", "token test", 200),
                            ("api.github.com", "/copilot_internal/user", "token test", 200),
                            (hostname, "/models/session/intent", "Bearer test", 403),
                            (hostname, "/models?prompt=query-marker", "Bearer denied-marker", 403),
                            (hostname, "/path-marker", "Bearer denied-marker", 403),
                            (hostname, "/agents/github-code-review", "Bearer test", 403),
                            (hostname, "/v1/models", "Bearer test", 403),
                            ("api.github.com", "/copilot_internal/user", "Bearer wrong", 403),
                        ]:
                            with self.subTest(host=host, path=route):
                                calls.clear()
                                versions = (
                                    {"editor-version": "VisualStudio/18.13.1+12511.8",
                                     "editor-plugin-version": "copilot-chat/18.13.1102+ec7dac2766",
                                     "copilot-integration-id": "vs-chat"} if host == business else
                                    {"editor-version": "vscode/1.123.4", "editor-plugin-version": "copilot-chat/1.22.3",
                                     "copilot-integration-id": "vscode-chat"}
                                )
                                conn = http.client.HTTPSConnection("127.0.0.1", ingress, timeout=3, context=tls, source_address=("127.0.0.2", 0))
                                conn.set_tunnel(host, 443, headers={"Proxy-Authorization": "Basic dGVzdDp0ZXN0"})
                                try:
                                    conn.request("GET", route, headers={
                                        "Host": host, "Authorization": credential, "X-Agent-Task-Id": "header-marker",
                                        "Accept": "header-marker", "User-Agent": "header-marker", "OpenAI-Intent": "model-access",
                                        "X-GitHub-Api-Version": "2025-10-01", **versions,
                                    })
                                    response = conn.getresponse()
                                    self.assertEqual(response.status, status)
                                    response.read()
                                finally:
                                    conn.close()
                                self.assertEqual(len(calls), int(status == 200))
                                if calls:
                                    received_path, headers = calls[0]
                                    self.assertEqual(received_path, route)
                                    expected = {"host": host, "authorization": credential, "accept": "application/json",
                                                "user-agent": "Neurwerk-Copilot-Proxy", "x-github-api-version": "2025-10-01",
                                                **versions}
                                    self.assertCountEqual([k for k, _ in headers], expected.keys())
                                    self.assertTrue(dict(headers) == expected, "unexpected upstream header value")
                        # Without an extProc peer in this standalone fixture, extra metadata
                        # must fail the backend allowlist. The translated suite exercises removal.
                        for name, value, status in [("Editor-Version", "new-editor/1.0", 200),
                                                    ("Copilot-Integration-Id", "new-ide", 200),
                                                    ("Editor-Plugin-Version", "plugin/3.1", 200),
                                                    ("X-Unknown-Context", "header-marker", 403)]:
                            calls.clear()
                            conn = http.client.HTTPSConnection("127.0.0.1", ingress, context=tls, timeout=3,
                                                               source_address=("127.0.0.2", 0))
                            conn.set_tunnel(hostname, headers={"Proxy-Authorization": "Basic dGVzdDp0ZXN0"})
                            try:
                                conn.request("GET", "/models", headers={name: value, "Authorization": "Bearer test"})
                                self.assertEqual(conn.getresponse().status, status, name)
                                self.assertEqual(len(calls), int(status == 200))
                                if calls:
                                    self.assertEqual(dict(calls[0][1])[name.lower()], value)
                            finally:
                                conn.close()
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
                captured = log.read_text()
                for marker in ("upstream-marker", "denied-marker", "query-marker", "path-marker", "header-marker",
                               "dGVzdDp0ZXN0", "http.path", "/copilot_internal/", "studio_copilot"):
                    self.assertFalse(marker in captured, "caller-controlled or request data appeared in gateway logs")


if __name__ == "__main__":
    unittest.main()
