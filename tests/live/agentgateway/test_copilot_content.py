"""Opt-in: run with the reviewed EXTPROC_ROOT environment, its tests, and Base chart helpers."""

import asyncio
import hashlib
import http.client
import json
import os
from pathlib import Path
from uuid import UUID
from datetime import datetime
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grpc.aio
import httpx
import pytest

from agentgateway_extproc.config.settings import EngineSettings
from agentgateway_extproc.controllers.grpc_servicer import ExtProcServicer
from agentgateway_extproc.gen import ext_proc_pb2_grpc
from agentgateway_extproc.lib.engine.client import EngineClient
from tests.conftest import REVERSIBLE_TOKEN, engine_reply, mock_http_session
from helm import documents, render, resource
from test_accounting import port
from test_agentgateway_inspection import binding_values
from test_admission import transformations
from test_copilot_proxy import inspection_tls, listener_policies
from test_streaming import HEADER, SHA256


HOST = "api.githubcopilot.com"
SUGGESTIONS = "copilot-proxy.githubusercontent.com"
MODEL = "provider-chat"
DESTINATION = "copilot/example"
NES = "copilot-nes-oct"
ENGINE = "gpt-41-copilot"
NES_DEST = "copilot/next-edit"
INLINE_DEST = "copilot/inline"
CHAT, RESPONSES, INLINE = [f"github-copilot-{kind}-v1" for kind in ("chat", "responses", "inline")]


def content_values(api_host=HOST, suggestion_host=SUGGESTIONS):
    values = binding_values()
    values["aiGateway"]["copilotProxy"] = {
        "enabled": True, "hostname": "private.example.test", "nodeName": "fixture-node", "hostIP": "100.64.0.8",
        "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": [api_host, suggestion_host],
    }
    values["authKeycloak"]["agentgatewayClientRoles"].extend(f"model:{d}:invoke" for d in (DESTINATION, NES_DEST, INLINE_DEST))
    subscription = {
        "enabled": True, "provider": "Copilot", "providerId": "github-copilot", "credentialSources": ["override"],
        "billingMode": "included",
        "routes": {"api": {"enabled": False}, "inspected": {"enabled": False}, "copilot": {"enabled": True}},
    }
    values["external-subscription-providers"] = [
        {**subscription, "id": "test-api", "upstreamURL": f"https://{api_host}", "profiles": [CHAT, RESPONSES],
         "models": [{"name": DESTINATION, "upstreamModel": MODEL}]},
        {**subscription, "id": "test-suggestions", "upstreamURL": f"https://{suggestion_host}", "profiles": [CHAT, INLINE],
         "models": [{"name": NES_DEST, "upstreamModel": NES}, {"name": INLINE_DEST, "upstreamModel": ENGINE}]},
    ]
    return values


@pytest.mark.parametrize("model_settings", [{"piiEnabled": False}, {"contentTracingEnabled": True}])
def test_refuse_uninspected_or_traced_copilot_models(model_settings):
    values = content_values()
    values["external-subscription-providers"][0]["models"][0].update(model_settings)
    rejection = render("agentgateway", values, check=False)
    assert rejection.returncode and "Copilot requires PII inspection" in rejection.stderr


def test_require_included_billing_on_copilot():
    values = content_values()
    del values["external-subscription-providers"][0]["billingMode"]
    rejection = render("agentgateway", values, check=False)
    assert rejection.returncode and "Copilot requires billingMode: included" in rejection.stderr


@pytest.mark.parametrize("api_host,suggestion_host", [
    (HOST, SUGGESTIONS), ("api.business.githubcopilot.com", "proxy.business.githubcopilot.com"),
    ("api.individual.githubcopilot.com", "proxy.individual.githubcopilot.com"),
])
def test_host_specific_routes_and_catalog(api_host, suggestion_host):
    rendered = render("agentgateway", content_values(api_host, suggestion_host))
    routes = [d["spec"] for d in documents(rendered) if d["kind"] == "HTTPRoute"
              and d["spec"]["parentRefs"][0]["name"] == "copilot-forward-proxy"]
    def paths(host):
        return {(m["method"], m["path"]["value"]) for route in routes if host in route["hostnames"]
                for rule in route["rules"] for m in rule["matches"]}
    assert paths(suggestion_host) == {("POST", "/chat/completions"), ("POST", f"/v1/engines/{ENGINE}/completions")}
    assert paths(api_host) == {("GET", "/models"), ("POST", "/chat/completions"), ("POST", "/responses")}
    catalog = json.loads(resource(rendered, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
    owner = next(e for e in catalog["external-subscription-providers"] if e["id"] == "test-suggestions")
    assert {d["id"]: d["profile_ids"] for d in owner["destinations"]} == {NES_DEST: [CHAT], INLINE_DEST: [INLINE]}


def content_route(rendered, host, binding_id, peer, processor):
    name = f"ai-{binding_id}-copilot"
    route = resource(rendered, "HTTPRoute", name)["spec"]
    assert route["parentRefs"] == [{"name": "copilot-forward-proxy", "sectionName": host.replace(".", "-")}]
    read = resource(rendered, "AgentgatewayPolicy", name + "-processing")["spec"]["traffic"]
    target = resource(rendered, "AgentgatewayBackend", name)["spec"]
    assert target["static"] == {"host": host, "port": 443}
    branches = []
    for branch in read["extProc"]["conditional"]:
        policy = branch["policy"]
        branches.append({
            "condition": branch["condition"], "host": processor,
            "failureMode": policy["failureMode"][0].lower() + policy["failureMode"][1:],
            "metadataContext": policy["metadataContext"],
            "processingOptions": {k: v[:1].lower() + v[1:] if isinstance(v, str) else v
                                  for k, v in policy["processingOptions"].items()},
        })
        assert branches[-1]["failureMode"] == "failClosed"
    return {
        "matches": [{"method": m["method"], "path": {"exact": m["path"]["value"]}}
                    for m in route["rules"][0]["matches"]],
        "policies": {"extProc": {"conditional": branches},
                     "authorization": {"rules": read["authorization"]["policy"]["matchExpressions"]},
                     "transformations": transformations(read["transformation"])},
        "backends": [{"host": peer, "policies": {
            "authorization": {"rules": target["policies"]["authorization"]["policy"]["matchExpressions"]},
        }}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("api_host,suggestion_host", [
    (HOST, SUGGESTIONS), ("api.business.githubcopilot.com", "proxy.business.githubcopilot.com"),
    ("api.individual.githubcopilot.com", "proxy.individual.githubcopilot.com"),
])
async def test_real_processor_on_inner_https(engine_reply, tmp_path, api_host, suggestion_host):
    binary = Path(os.environ["AGENTGATEWAY_BIN"])
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == SHA256
    fixtures = Path(os.environ["EXTPROC_ROOT"]) / "tests/fixtures"
    rendered = render("agentgateway", content_values(api_host, suggestion_host))
    parameters = resource(rendered, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]
    engine_available = True
    provider_failure = False
    forwarded, analyses = [], []
    bridge_ids, expected_events = [], {}
    credential = "Bearer tid=fixture;exp=1:signature"
    allowed_key = "Basic Zml4dHVyZTphbGxvdw=="
    limited_key = "Basic Zml4dHVyZTpsaW1pdGVk"
    private = "Jane Doe"

    def analyze(request):
        if not engine_available:
            return httpx.Response(503)
        wire = json.loads(request.content)
        analyses.append(wire["destination_model"])
        segments = wire["segments"]
        assert wire["scope"] == "request" and wire["text_pii_enabled"]
        changed = sum(row["text"].count(private) for row in segments)
        assert changed
        reply = {k: v for k, v in engine_reply.items() if k != "request"}
        reply.update(api_version="v2", entity_counts={"PERSON": changed}, route_class="general",
                     segments=[{**row, "text": row["text"].replace(private, REVERSIBLE_TOKEN)} for row in segments])
        reply["analysis"]["text_leaf_count"] = len(segments)
        reply["report"]["rows"][0].update(detected_count=changed, transformed_count=changed)
        return httpx.Response(200, json=reply)

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path == "/validate/proxy":
                key = self.headers.get("proxy-authorization")
                bridge_ids.append(self.headers["x-request-id"])
                self.send_response(200 if key in (allowed_key, limited_key) else 403)
                self.send_header("x-request-id", self.headers["x-request-id"])
                self.send_header(HEADER, json.dumps({
                    "contract_version": 1, "principal_id": "test-user", "credential_kind": "personal",
                    "credential_id": "test-id", "account_email": None,
                    "permissions": ["llm:invoke"] + [f"model:{d}:invoke" for d in (
                        (DESTINATION, INLINE_DEST, NES_DEST) if key == allowed_key else (INLINE_DEST,)
                    )],
                }))
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers["content-length"]))
            forwarded.append((self.path, dict((k.lower(), v) for k, v in self.headers.items()), data))
            if provider_failure:
                self.send_response(429)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"private-provider-error-marker"}}')
                return
            if self.path.startswith("/v1/engines"):
                event = {"choices": [{"index": 0, "text": REVERSIBLE_TOKEN, "finish_reason": "stop"}]}
                response = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
                mime = "text/event-stream"
            elif json.loads(data)["model"] == NES:
                event = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": NES,
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": REVERSIBLE_TOKEN},
                                      "finish_reason": "stop"}]}
                response = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
                mime = "text/event-stream"
            else:
                kind = "chat" if self.path == "/chat/completions" else "responses"
                response = (fixtures / f"openai-{kind}-response.json").read_text().replace(private, REVERSIBLE_TOKEN).encode()
                mime = "application/json"
            self.send_response(200)
            self.send_header("content-type", mime)
            self.send_header("content-length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    async with mock_http_session(transport=httpx.MockTransport(analyze)) as session:
        processor = ExtProcServicer(EngineClient(EngineSettings(base_url="https://engine.example.test"), session))
        server = grpc.aio.server()
        ext_proc_pb2_grpc.add_ExternalProcessorServicer_to_server(processor, server)
        processor_port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        try:
            with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as service:
                thread = threading.Thread(target=service.serve_forever, daemon=True)
                thread.start()
                peer = f"127.0.0.1:{service.server_port}"
                tls, tls_config = inspection_tls(tmp_path)
                proxy = port()
                config = {
                    "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off",
                               "enableIpv6": False, "workerThreads": 1, "logging": {"format": parameters["logging"]["format"]}},
                    "frontendPolicies": {"accessLog": parameters["rawConfig"]["frontendPolicies"]["accessLog"]},
                    "binds": [{"port": proxy, "tunnelProtocol": "connect", "listeners": []},
                              {"port": 443, "mode": "internal", "listeners": [{
                                  "protocol": "HTTPS", "hostname": host, "tls": tls_config,
                                  "policies": listener_policies(rendered, host, peer),
                                  "routes": [content_route(rendered, host, binding_id, peer, f"127.0.0.1:{processor_port}")],
                              } for host, binding_id in [(api_host, "test-api"), (suggestion_host, "test-suggestions")]]}],
                }
                path = tmp_path / "config.json"
                path.write_text(json.dumps(config))
                log = tmp_path / "gateway.log"
                with log.open("w") as stream:
                    proc = subprocess.Popen([binary, "-f", path], stdout=stream, stderr=stream,
                                            env={"HOME": str(tmp_path), "PATH": os.defpath, "RUST_LOG": parameters["logging"]["level"]})
                    try:
                        for _ in range(100):
                            assert proc.poll() is None, log.read_text()
                            try:
                                with socket.create_connection(("127.0.0.1", proxy), timeout=0.1):
                                    break
                            except OSError:
                                await asyncio.sleep(0.05)

                        def post(route, payload, key, host, authority=None):
                            conn = http.client.HTTPSConnection("127.0.0.1", proxy, context=tls, timeout=5)
                            conn.set_tunnel(host, headers={"Proxy-Authorization": key})
                            try:
                                conn.request("POST", route, json.dumps(payload), {
                                    "Host": authority or host, "Content-Type": "application/json", "Authorization": credential,
                                    "Editor-Version": "vscode/1.123.4", "X-Initiator": "user",
                                    "X-Request-Id": "untrusted-id-marker", "X-User-Id": "untrusted-subject-marker",
                                })
                                response = conn.getresponse()
                                return response.status, response.read()
                            finally:
                                conn.close()

                        chat = {"model": MODEL, "messages": [{"role": "user", "content": private}]}
                        responses = {"model": MODEL, "input": private, "store": False}
                        inline = {"prompt": private, "suffix": "suffix", "n": 1, "stream": True, "extra": {},
                                  "temperature": 0.1, "top_p": 1, "stop": ["\n"], "max_tokens": 64}
                        nes = json.loads((fixtures / "copilot-nes-request.json").read_text())
                        inline_path = f"/v1/engines/{ENGINE}/completions"
                        for route, payload, key, host, authority, destination in [
                            ("/chat/completions", chat, allowed_key, api_host, None, DESTINATION),
                            ("/responses", responses, allowed_key, api_host, api_host + ":443", DESTINATION),
                            ("/chat/completions", nes, allowed_key, suggestion_host, None, NES_DEST),
                            (inline_path, inline, limited_key, suggestion_host, None, INLINE_DEST),
                            ("/chat/completions", nes, limited_key, suggestion_host, None, None),
                            ("/chat/completions", chat, limited_key, api_host, None, None),
                            ("/responses", {**responses, "model": "unconfigured"}, allowed_key, api_host, None, None),
                            ("/chat/completions", chat, allowed_key, api_host, "other.example.test", None),
                            ("/chat/completions", {**nes, "model": ENGINE}, allowed_key, suggestion_host, None, None),
                            ("/chat/completions", {**nes, "tools": [{"type": "function"}]}, allowed_key, suggestion_host, None, None),
                            ("/chat/completions", {**chat, "model": NES}, allowed_key, suggestion_host, None, None),
                            ("/chat/completions", chat, allowed_key, suggestion_host, None, None),
                            ("/responses", responses, allowed_key, suggestion_host, None, None),
                            (f"/v1/engines/{NES}/completions", inline, allowed_key, suggestion_host, None, None),
                            (inline_path, {**inline, "model": ENGINE}, allowed_key, suggestion_host, None, None),
                        ]:
                            forwarded.clear()
                            analyses.clear()
                            status, body = await asyncio.to_thread(post, route, payload, key, host, authority)
                            if destination:
                                assert status == 200, (host, route, status)
                                assert analyses == [destination]
                                assert len(forwarded) == 1
                                upstream_path, headers, data = forwarded[0]
                                assert upstream_path == route and private.encode() not in data and REVERSIBLE_TOKEN.encode() in data
                                auth_ok = headers.get("authorization") == credential and "proxy-authorization" not in headers
                                assert auth_ok
                                assert headers["editor-version"] == "vscode/1.123.4" and headers["x-initiator"] == "user"
                                assert private.encode() in body and REVERSIBLE_TOKEN.encode() not in body
                                profile = INLINE if destination == INLINE_DEST else RESPONSES if route == "/responses" else CHAT
                                expected_events[bridge_ids[-1]] = (destination, profile, status, "success")
                            else:
                                assert status >= 400 and len(forwarded) == 0 and not analyses
                        provider_failure = True
                        status, _ = await asyncio.to_thread(post, "/chat/completions", chat, allowed_key, api_host)
                        assert status >= 400 and len(forwarded) == 1
                        expected_events[bridge_ids[-1]] = (DESTINATION, CHAT, status, "failure")
                        provider_failure = False
                        forwarded.clear()
                        engine_available = False
                        status, _ = await asyncio.to_thread(post, "/chat/completions", nes, allowed_key, suggestion_host)
                        assert status >= 400 and len(forwarded) == 0
                        engine_available = True
                        await server.stop(0)
                        status, _ = await asyncio.to_thread(post, inline_path, inline, limited_key, suggestion_host)
                        assert status >= 400 and len(forwarded) == 0
                    finally:
                        proc.kill()
                        proc.wait(timeout=5)
                        service.shutdown()
                        thread.join(timeout=3)
                captured = log.read_text()
                forbidden = (credential, allowed_key, limited_key, private, REVERSIBLE_TOKEN, "/chat/completions", "/responses",
                             "/v1/engines/", "untrusted-id-marker", "untrusted-subject-marker", "private-provider-error-marker")
                assert not any(marker in captured for marker in forbidden)
                events = []
                for line in map(json.loads, captured.splitlines()):
                    if line.get("scope") == "request":
                        assert set(line) == {"time", "level", "scope", "studio_copilot"}
                        events.append(line["studio_copilot"])
                assert len(events) == len(expected_events) == len({e["id"] for e in events}) == 5
                for event in events:
                    request_id = event["id"]
                    assert UUID(request_id).version == 4 and datetime.fromisoformat(event["occurred_at"]).utcoffset() is not None
                    destination, profile, status, outcome = expected_events[request_id]
                    assert event == {
                        "version": 1, "id": request_id, "occurred_at": event["occurred_at"], "http_status": status,
                        "outcome": outcome, "cost_usd": 0, "request_text_inspection": "scanned",
                        "dimensions": {"principal_id": "test-user", "model": destination, "destination_id": destination,
                                       "destination_kind": "model", "provider_id": "github-copilot",
                                       "binding_id": "test-api" if destination == DESTINATION else "test-suggestions",
                                       "protocol_profile": profile, "operation_id": "create", "entry_mode": "forward_proxy",
                                       "provider_credential_source": "override", "billing_classification": "subscription"},
                    }
        finally:
            await server.stop(0)
