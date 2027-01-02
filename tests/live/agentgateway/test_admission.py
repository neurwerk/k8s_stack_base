"""Opt-in raw-wire admission and full transformation chain on pinned native 1.8.0.

Synthetic Bridge, local signing keys and upstream only: no extProc or provider API.
"""

import base64
import copy
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_accounting import port, post
from test_streaming import HEADER, SHA256
from helm import render, resource
from test_agentgateway_grouped import catalog
from test_agentgateway_inspection import binding_values


def transformations(value):
    """Translate chart action lists/conditional envelopes to the native local API."""
    if "conditional" in value:
        return {"conditional": [{"condition": branch["condition"], **transformations(branch["policy"])}
                                for branch in value["conditional"]]}
    result = copy.deepcopy(value)
    for direction in result.values():
        for action in ["set", "add"]:
            if action in direction:
                direction[action] = {item["name"]: item["value"] for item in direction[action]}
    return result


def jwt_fixture(directory, policy):
    """Use a throwaway issuer in place of the network JWKS endpoint."""
    key = directory / "issuer.key"
    subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
    modulus = subprocess.check_output(["openssl", "rsa", "-in", key, "-noout", "-modulus"])

    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    jwk = {"kty": "RSA", "kid": "test", "alg": "RS256", "e": "AQAB",
           "n": encode(bytes.fromhex(modulus.decode().split("=")[1]))}
    config = {"issuer": "https://issuer.example.test", "audiences": ["agentgateway"],
              "jwks": json.dumps({"keys": [jwk]}), "mode": "permissive", "location": policy["location"]}

    def sign(client):
        claims = {"iss": config["issuer"], "aud": "agentgateway", "azp": client, "sub": "jwt-user",
                  "typ": "Bearer", "exp": int(time.time()) + 120,
                  "resource_access": {"agentgateway": {"roles": ["llm:invoke"]}}}
        data = ".".join(encode(json.dumps(value).encode()) for value in ({"alg": "RS256", "kid": "test"}, claims))
        signed = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", key], input=data.encode())
        return f"Bearer {data}.{encode(signed)}"

    return config, sign


class AdmissionTest(unittest.TestCase):
    def test_raw_credentials_and_full_native_transformation_chain(self):
        binary = Path(os.environ.get("AGENTGATEWAY_BIN", ""))
        self.assertTrue(binary.is_file() and os.access(binary, os.X_OK), "SETUP: supply AGENTGATEWAY_BIN")
        self.assertEqual(hashlib.sha256(binary.read_bytes()).hexdigest(), SHA256)
        values = binding_values()
        values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": ["context7"],
                                 "catalog": {"presets": {"context7": {"enabled": True}}}}
        values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
        values["aiGateway"]["approvedOidcClients"] = [
            {"clientId": "other-client", "bindings": ["openai"]},
            {"clientId": "tool-client", "bindings": ["mcp-context7"]},
        ]
        rendered = render("agentgateway", values)
        identity = {
            "contract_version": 1, "principal_id": "synthetic-principal",
            "credential_id": "synthetic-key", "credential_kind": "personal", "account_email": None,
            "permissions": values["authKeycloak"]["agentgatewayClientRoles"],
        }
        upstream_calls, auth_calls = [], []
        upstream_status = 200

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", "0")))
                if self.path == "/control/v1/chat/completions":
                    body = json.dumps({"id": "control", "object": "chat.completion", "created": 1, "model": "control",
                                       "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                                    "finish_reason": "stop"}],
                                       "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.do_GET()

            do_PUT = do_DELETE = do_POST

            def do_GET(self):
                if self.path in ["/validate/neurwerk", "/validate/proxy"]:
                    auth_calls.append((self.path, dict(self.headers)))
                    valid = (self.headers.get("authorization") == "Bearer synthetic-platform"
                             if self.path == "/validate/neurwerk" else
                             self.headers.get("proxy-authorization") == "Basic c3ludGhldGljOnN5bnRoZXRpYw==")
                    self.send_response(200 if valid else 403)
                    self.send_header(HEADER, json.dumps(identity))
                    self.send_header("x-request-id", self.headers["x-request-id"])
                else:
                    upstream_calls.append((self.path, dict(self.headers)))
                    self.send_response(upstream_status)
                    if upstream_status == 403:
                        body = b"authorization failed"
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    # Verify the rendered response sanitation too.
                    self.send_header("x-neurwerk-credential-mode", "upstream-sentinel")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            pre = resource(rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
            auth = pre["extAuth"]["conditional"][0]["policy"]["http"]
            gateways, routes, ports = {}, [], {}
            for name, route_name in [
                ("openai", "ai-openai-api-processing"), ("local", "ai-local-api-processing"),
                ("override", "ai-openai-api-override-processing"),
                ("mcp", "mcp-context7-policy"), ("discovery", "ai-openai-model-discovery-processing"),
                ("discovery-override", "ai-openai-override-model-discovery-processing"),
                ("inspected", "ai-openai-proxy-processing"),
            ]:
                selected_pre = (resource(rendered, "AgentgatewayPolicy", "ai-admission-inspect-openai")["spec"]["traffic"]
                                if name == "inspected" else pre)
                auth = selected_pre["extAuth"]["conditional"][0]["policy"]["http"]
                gateway = ports[name] = port()
                gateways[name] = {
                    "port": gateway, "bindAddress": "127.0.0.1",
                    "extAuthz": {"host": f"127.0.0.1:{server.server_port}",
                                 "includeRequestHeaders": auth["allowedRequestHeaders"], "protocol": {"http": {
                                     "path": auth["path"], "addRequestHeaders": auth["addRequestHeaders"],
                                     "metadata": auth["responseMetadata"], "includeResponseHeaders": [],
                                 }}},
                    "authorization": {"rules": [{"allow": selected_pre["authorization"]["policy"]["matchExpressions"][0]}]},
                    "transformations": transformations(selected_pre["transformation"]),
                }
                traffic = resource(rendered, "AgentgatewayPolicy", route_name)["spec"]["traffic"]
                policies = {"authorization": {"rules": [{
                    "allow": traffic["authorization"]["policy"]["matchExpressions"][0],
                }]}}
                if "transformation" in traffic:
                    policies["transformations"] = transformations(traffic["transformation"])
                # Observe trusted metadata after gateway stripping and route admission.
                backend_policies = {"transformations": {"request": {"set": {
                    "x-test-frozen-source": 'has(metadata.neurwerk_admission) ? metadata.neurwerk_admission.provider_credential_source : (has(metadata.neurwerk_identity.provider_credential_source) && metadata.neurwerk_identity.provider_credential_source != null ? metadata.neurwerk_identity.provider_credential_source : "absent")',
                }}}}
                routes.append({"gateways": name, "policies": policies, "backends": [{
                    "host": f"127.0.0.1:{server.server_port}", "policies": backend_policies,
                }]})
                if name == "mcp":
                    route = resource(rendered, "HTTPRoute", "mcp-context7-route")
                    listener = route["spec"]["parentRefs"][0]["sectionName"]
                    routes[-1].update(gateways=listener, name=route["metadata"]["name"],
                                      namespace=route["metadata"]["namespace"])
                    mcp = gateways[listener] = gateways.pop(name)
                    branch = pre["extAuth"]["conditional"][0]
                    mcp["extAuthz"] = {"conditional": [{"condition": branch["condition"], **mcp["extAuthz"]}]}
            inspected_gateway = gateways.pop("inspected")
            inspected_gateway.pop("port")
            inspected_gateway.pop("bindAddress")
            inspected_route = routes.pop()
            inspected_route.pop("gateways")
            raw = resource(rendered, "AgentgatewayParameters", "infra-agentgateway-parameters")["spec"]["rawConfig"]
            access = raw["frontendPolicies"]["accessLog"]
            self.assertNotIn("mcp_grant_denial", json.dumps([access["database"], raw["config"].get("tracing")]))
            control, admin = port(), port()
            gateways["control"] = {"port": control, "bindAddress": "127.0.0.1"}
            config = {
                "config": {"enableIpv6": False, "adminAddr": f"127.0.0.1:{admin}", "statsAddr": "off",
                           "readinessAddr": "off", "workerThreads": "1",
                           "logging": {"level": "info", "format": "json"}},
                "frontendPolicies": {"accessLog": access},
                "llm": {"gateways": "control", "models": [{"name": "control", "provider": "openAI",
                        "params": {"baseUrl": f"http://127.0.0.1:{server.server_port}/control/v1"}}]},
                "gateways": gateways, "routes": routes,
                "binds": [
                    {"port": port(), "protocol": "HTTP", "tunnelProtocol": "connect", "listeners": []},
                    {"port": ports["inspected"], "mode": "internal", "protocol": "HTTP", "listeners": [{
                        "hostname": "provider.example.test", "protocol": "HTTP", "policies": inspected_gateway,
                        "routes": [inspected_route],
                    }]},
                ],
            }
            with tempfile.TemporaryDirectory(prefix="gateway-admission-", dir=os.environ.get("TMPDIR", "/tmp/opencode")) as temporary:
                log_path = Path(temporary) / "gateway.log"
                config_path = Path(temporary) / "config.json"
                config["config"]["logging"]["database"] = {"url": f"sqlite://{temporary}/requests.sqlite"}
                mcp["jwtAuth"], sign = jwt_fixture(Path(temporary), pre["jwtAuthentication"])
                config_path.write_text(json.dumps(config))
                with log_path.open("w") as log:
                    process = subprocess.Popen([str(binary.resolve()), "-f", str(config_path)], stdout=log, stderr=log,
                                               env={"PATH": os.defpath, "HOME": temporary})
                    try:
                        for _ in range(100):
                            self.assertIsNone(process.poll(), log_path.read_text())
                            try:
                                with socket.create_connection(("127.0.0.1", ports["openai"]), timeout=0.1):
                                    break
                            except OSError:
                                time.sleep(0.05)
                        else:
                            self.fail("gateway not ready: " + log_path.read_text())

                        selector = "X-Neurwerk-Credential-Mode"
                        platform = ("Authorization", "Bearer synthetic-platform")
                        override = ("Authorization-Neurwerk", "Bearer synthetic-platform")
                        provider = ("Authorization", "Bearer synthetic-provider")
                        paths = {
                            "openai": "/bindings/openai/v1/chat/completions",
                            "local": "/bindings/local/v1/chat/completions",
                            "override": "/override/bindings/openai/v1/chat/completions",
                            "mcp": "/mcp/context7",
                            "discovery": "/bindings/openai/v1/models",
                            "discovery-override": "/override/bindings/openai/v1/models",
                            "inspected": "/v1/chat/completions",
                        }
                        cases = [
                            ("openai", [], 403, None),
                            ("local", [], 403, None),
                            ("mcp", [], 403, None),
                            ("openai", [platform], 200, "global"),
                            ("local", [platform], 200, "none"),
                            ("mcp", [platform], 200, "none"),
                            ("openai", [override], 403, None),
                            ("openai", [("x-neurwerk-authorization", platform[1])], 403, None),
                            ("openai", [("Authorization", "Basic incidental")], 403, None),
                            ("openai", [("Authorization", "Bearer malformed token")], 403, None),
                            ("openai", [("Authorization", "")], 403, None),
                            ("openai", [platform, platform], 403, None),
                            ("openai", [("Authorization", platform[1] + "," + platform[1])], 403, None),
                            ("openai", [platform, (selector, "override,global"), (selector.lower(), "")], 200, "global"),
                            ("openai", [platform, override, override, ("x-api-key", "ignored"), ("Cookie", "ignored")], 200, "global"),
                            ("override", [override, provider], 200, "override"),
                            ("override", [provider], 403, None),
                            ("override", [override], 403, None),
                            ("override", [override, provider, provider], 403, None),
                            ("override", [override, ("Authorization", "Bearer malformed token")], 403, None),
                            ("override", [override, ("Authorization", provider[1] + "," + provider[1])], 403, None),
                            ("override", [override, override, provider], 403, None),
                            ("override", [("Authorization-Neurwerk", "Bearer malformed token"), provider], 403, None),
                            ("override", [("x-neurwerk-authorization", platform[1]), provider], 403, None),
                            ("override", [override, provider, (selector, "global"), ("x-api-key", "ignored"), ("Cookie", "ignored")], 200, "override"),
                            ("discovery", [platform], 200, "global"),
                            ("discovery", [], 403, None),
                            ("discovery-override", [override], 200, "override"),
                            ("discovery-override", [override, provider], 200, "override"),
                            ("discovery-override", [provider], 403, None),
                        ]
                        cases = [(*case, {}, None) for case in cases] + [
                            ("inspected", [], 403, None, {}, None),
                            ("inspected", [provider], 200, "override", {}, None),
                            ("inspected", [provider, provider], 403, None, {}, None),
                            ("inspected", [(selector, "global"), provider], 200, "override", {selector: "global"}, None),
                            ("inspected", [provider], 403, None, {"Proxy-Authorization": "Basic invalid"}, None),
                            ("inspected", [provider], 403, None, {"proxy-authorization": "Basic c3ludGhldGljOnN5bnRoZXRpYw=="}, None),
                            ("openai", [platform], 403, None, {}, "provider:openai:global-use"),
                            ("override", [override, provider], 200, "override", {}, "provider:openai:global-use"),
                            ("local", [platform], 403, None, {}, "llm:invoke"),
                        ]
                        for name, lines, expected, source, connect_headers, denied_permission in cases:
                            with self.subTest(name=name, lines=lines, denied_permission=denied_permission):
                                upstream_calls.clear()
                                auth_calls.clear()
                                identity["permissions"] = [permission for permission in values["authKeycloak"]["agentgatewayClientRoles"]
                                                           if permission != denied_permission]
                                conn = http.client.HTTPConnection("127.0.0.1", config["binds"][0]["port"]
                                                                  if name == "inspected" else ports[name], timeout=5)
                                try:
                                    if name == "inspected":
                                        conn.set_tunnel("provider.example.test", ports[name], headers={
                                            "Proxy-Authorization": "Basic c3ludGhldGljOnN5bnRoZXRpYw==", **connect_headers,
                                        })
                                        # CONNECT may succeed; rejection belongs to the tunneled request.
                                        conn.connect()
                                    conn.putrequest("GET" if name.startswith("discovery") else "POST", paths[name], skip_host=True)
                                    conn.putheader("Host", "provider.example.test")
                                    conn.putheader("x-agentgateway-auth-context", '{"provider_credential_source":"spoof"}')
                                    for header, value in lines:
                                        # Separate putheader calls produce actual repeated wire lines.
                                        conn.putheader(header, value)
                                    conn.putheader("Content-Length", "2")
                                    conn.endheaders(b"{}")
                                    response = conn.getresponse()
                                    response.read()
                                    self.assertEqual(response.status, expected, log_path.read_text())
                                    self.assertIsNone(response.getheader(selector))
                                finally:
                                    conn.close()
                                self.assertEqual(len(upstream_calls), int(expected == 200))
                                if expected == 200:
                                    sent = {key.lower(): value for key, value in upstream_calls[0][1].items()}
                                    self.assertEqual(sent["x-test-frozen-source"], source)
                                    for header in ["x-agentgateway-auth-context", "proxy-authorization", "authorization-neurwerk",
                                                   "x-neurwerk-authorization", selector.lower(), "x-api-key", "cookie"]:
                                        self.assertNotIn(header, sent)
                                    self.assertEqual(len(auth_calls), 1)
                                    bridge = {key.lower(): value for key, value in auth_calls[0][1].items()}
                                    if name == "inspected":
                                        self.assertEqual(bridge["proxy-authorization"], "Basic c3ludGhldGljOnN5bnRoZXRpYw==")
                                        self.assertNotIn("authorization", bridge)
                                    else:
                                        self.assertEqual(bridge["authorization"], platform[1])
                                    self.assertEqual(sent.get("authorization"), platform[1] if name.startswith("discovery")
                                                     else provider[1] if source == "override" else None)
                        # The authorized upstream deliberately returns the same status and text as RBAC.
                        upstream_status = 403
                        expected_events = {}
                        for method, path, kind, grants, audit, writes in [
                            ("POST", paths["mcp"], "personal", ["llm:invoke", "mcp:other:invoke"], True, 0),
                            ("GET", paths["mcp"], "managed", ["llm:invoke"], True, 0),
                            ("DELETE", paths["mcp"], "personal", ["llm:invoke"], True, 0),
                            ("PUT", paths["mcp"], "personal", ["llm:invoke"], False, 0),
                            ("POST", "/mcp/other", "personal", ["llm:invoke"], False, 0),
                            ("POST", paths["mcp"], "personal", [], False, 0),
                            ("POST", paths["mcp"], "bad-kind", ["llm:invoke"], False, 0),
                            ("POST", paths["mcp"], "other-client", None, False, 0),
                            ("POST", paths["mcp"], "agentgateway", None, True, 0),
                            ("POST", paths["mcp"], "tool-client", None, True, 0),
                            ("POST", paths["mcp"], "managed", ["llm:invoke", "mcp:context7:invoke"], False, 1),
                        ]:
                            upstream_calls.clear()
                            auth_calls.clear()
                            if grants is not None:
                                identity.update(credential_kind=kind, permissions=grants)
                            conn = http.client.HTTPConnection("127.0.0.1", ports["mcp"], timeout=5)
                            try:
                                conn.request(method, path, b'{"value":"not-logged"}', headers={
                                    "Authorization": platform[1] if grants is not None else sign(kind),
                                    "x-request-id": "spoof", HEADER: '{"principal_id":"spoof"}',
                                })
                                response = conn.getresponse()
                                response.read()
                                self.assertEqual(response.status, 403, (method, kind))
                            finally:
                                conn.close()
                            self.assertEqual(len(upstream_calls), writes)
                            self.assertEqual(len(auth_calls), int(grants is not None))
                            if audit and grants is not None:
                                request_id = {k.lower(): v for k, v in auth_calls[0][1].items()}["x-request-id"]
                                self.assertEqual(str(uuid.UUID(request_id)), request_id)
                                expected_events[request_id] = kind
                        # A real LLM operation after the denials proves the database is collecting.
                        status, _ = post(control, "/v1/chat/completions", {
                            "model": "control", "messages": [{"role": "user", "content": "control"}],
                        })
                        self.assertEqual(status, 200)
                        for _ in range(100):
                            status, payload = post(admin, "/api/logs/search", {"limit": 100, "includeAttributes": True})
                            self.assertEqual(status, 200)
                            stored = json.loads(payload)["logs"]
                            if stored:
                                break
                            time.sleep(0.05)
                        self.assertEqual(len(stored), 1)
                        self.assertEqual(stored[0]["usage"]["totalTokens"], 3)
                        self.assertNotIn("mcp_grant_denial", stored[0]["attributes"])
                    finally:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                self.assertEqual(len(expected_events), 3)
                rows = [json.loads(line) for line in log_path.read_text().splitlines() if line.startswith("{")]
                events = [row for row in rows if row.get("mcp_grant_denial") is not None]
                self.assertEqual(len(events), 5)
                self.assertEqual(len({r["mcp_grant_denial"]["request_id"] for r in events}), len(events))
                self.assertEqual({r.get("neurwerk.app_id") for r in events}, {None, "agentgateway", "tool-client"})
                for row in events:
                    self.assertIsNone(row.get("studio_mcp"))
                    self.assertIsNone(row.get("neurwerk.dispatch_attempted"))
                    event = row["mcp_grant_denial"]
                    request_id = event["request_id"]
                    self.assertEqual(request_id, row["neurwerk.request_id"])
                    self.assertEqual(str(uuid.UUID(request_id)), request_id)
                    key = expected_events.pop(request_id, None)
                    actor = ({"principal_id": "synthetic-principal", "credential_id": "synthetic-key",
                              "credential_kind": key} if key else {"principal_id": "jwt-user"})
                    self.assertEqual(event, {
                        **actor, "request_id": request_id, "decision": "permission_denied",
                        "stage": "route_authorization", "entry_mode": "api", "transport": "http",
                        "policy_revision": catalog(rendered)["policy_revision"],
                        "destination_kind": "mcp", "destination_id": "context7", "binding_id": "mcp-context7",
                        "protocol_profile": "mcp-streamable-http-v1", "operation_id": "exchange",
                    })
                self.assertFalse(expected_events)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
