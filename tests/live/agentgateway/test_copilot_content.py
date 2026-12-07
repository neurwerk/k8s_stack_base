"""Opt-in: run with the reviewed EXTPROC_ROOT environment, its tests, and Base chart helpers."""

import asyncio
import hashlib
import http.client
import json
import os
from pathlib import Path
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
from helm import render, resource
from test_accounting import port
from test_agentgateway_inspection import binding_values
from test_admission import transformations
from test_copilot_proxy import inspection_tls, listener_policies
from test_streaming import HEADER, SHA256


HOST = "api.githubcopilot.com"
MODEL = "provider-chat"
DESTINATION = "copilot/example"
GRANT = f"model:{DESTINATION}:invoke"
PROFILES = [f"github-copilot-{kind}-v1" for kind in ("chat", "responses", "inline")]


def content_values():
    values = binding_values()
    values["aiGateway"]["copilotProxy"] = {
        "enabled": True, "hostname": "private.example.test", "hostIP": "100.64.0.8",
        "allowedSourceCIDRs": ["100.64.0.9/32"], "inferenceHosts": [HOST],
    }
    values["authKeycloak"]["agentgatewayClientRoles"].append(GRANT)
    values["external-subscription-providers"] = [{
        "id": "test-copilot", "enabled": True, "provider": "Copilot", "providerId": "github-copilot",
        "upstreamURL": f"https://{HOST}", "credentialSources": ["override"],
        "routes": {"api": {"enabled": False}, "inspected": {"enabled": False}, "copilot": {"enabled": True}},
        "profiles": PROFILES, "models": [{"name": DESTINATION, "upstreamModel": MODEL}],
    }]
    return values


@pytest.mark.parametrize("model_settings", [{"piiEnabled": False}, {"contentTracingEnabled": True}])
def test_refuse_uninspected_or_traced_copilot_models(model_settings):
    values = content_values()
    values["external-subscription-providers"][0]["models"][0].update(model_settings)
    rejection = render("agentgateway", values, check=False)
    assert rejection.returncode and "Copilot requires PII inspection" in rejection.stderr


def content_route(rendered, peer, processor):
    name = "ai-test-copilot-copilot"
    route = resource(rendered, "HTTPRoute", name)["spec"]
    assert route["parentRefs"] == [{"name": "copilot-forward-proxy", "sectionName": HOST.replace(".", "-")}]
    read = resource(rendered, "AgentgatewayPolicy", name + "-processing")["spec"]["traffic"]
    target = resource(rendered, "AgentgatewayBackend", name)["spec"]
    assert target["static"] == {"host": HOST, "port": 443}
    branches = []
    for branch in read["extProc"]["conditional"]:
        policy = branch["policy"]
        branches.append({
            "condition": branch["condition"], "host": processor, "failureMode": "failClosed",
            "metadataContext": policy["metadataContext"],
            "processingOptions": {k: v[:1].lower() + v[1:] if isinstance(v, str) else v
                                  for k, v in policy["processingOptions"].items()},
        })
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
async def test_real_processor_on_inner_https(engine_reply, tmp_path):
    binary = Path(os.environ["AGENTGATEWAY_BIN"])
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == SHA256
    fixtures = Path(os.environ["EXTPROC_ROOT"]) / "tests/fixtures"
    rendered = render("agentgateway", content_values())
    forwarded, analyses = [], []
    credential = "Bearer tid=fixture;exp=1:signature"
    allowed_key = "Basic Zml4dHVyZTphbGxvdw=="
    limited_key = "Basic Zml4dHVyZTpsaW1pdGVk"
    private = "Jane Doe"

    def analyze(request):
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
                self.send_response(200 if key in (allowed_key, limited_key) else 403)
                self.send_header("x-request-id", self.headers["x-request-id"])
                self.send_header(HEADER, json.dumps({
                    "contract_version": 1, "principal_id": "test-user", "credential_kind": "personal",
                    "credential_id": "test-id", "account_email": None,
                    "permissions": ["llm:invoke"] + ([GRANT] if key == allowed_key else []),
                }))
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers["content-length"]))
            forwarded.append((self.path, dict((k.lower(), v) for k, v in self.headers.items()), data))
            if self.path.startswith("/v1/engines"):
                event = {"choices": [{"index": 0, "text": REVERSIBLE_TOKEN, "finish_reason": "stop"}]}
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
                               "enableIpv6": False, "workerThreads": 1},
                    "binds": [{"port": proxy, "tunnelProtocol": "connect", "listeners": []},
                              {"port": 443, "mode": "internal", "listeners": [{
                                  "protocol": "HTTPS", "hostname": HOST, "tls": tls_config,
                                  "policies": listener_policies(rendered, HOST, peer),
                                  "routes": [content_route(rendered, peer, f"127.0.0.1:{processor_port}")],
                              }]}],
                }
                path = tmp_path / "config.json"
                path.write_text(json.dumps(config))
                log = tmp_path / "gateway.log"
                with log.open("w") as stream:
                    proc = subprocess.Popen([binary, "-f", path], stdout=stream, stderr=stream,
                                            env={"HOME": str(tmp_path), "PATH": os.defpath})
                    try:
                        for _ in range(100):
                            assert proc.poll() is None, log.read_text()
                            try:
                                with socket.create_connection(("127.0.0.1", proxy), timeout=0.1):
                                    break
                            except OSError:
                                await asyncio.sleep(0.05)

                        def post(route, payload, key, authority):
                            conn = http.client.HTTPSConnection("127.0.0.1", proxy, context=tls, timeout=5)
                            conn.set_tunnel(HOST, headers={"Proxy-Authorization": key})
                            try:
                                conn.request("POST", route, json.dumps(payload), {
                                    "Host": authority, "Content-Type": "application/json", "Authorization": credential,
                                    "Editor-Version": "vscode/1.123.4", "X-Initiator": "user",
                                })
                                response = conn.getresponse()
                                return response.status, response.read()
                            finally:
                                conn.close()

                        chat = {"model": MODEL, "messages": [{"role": "user", "content": private}]}
                        responses = {"model": MODEL, "input": private, "store": False}
                        inline = {"prompt": private, "suffix": "suffix", "n": 1, "stream": True, "extra": {},
                                  "temperature": 0.1, "top_p": 1, "stop": ["\n"], "max_tokens": 64}
                        for route, payload, key, authority, allowed in [
                            ("/chat/completions", chat, allowed_key, HOST, True),
                            ("/chat/completions", {**chat, "prediction": {"type": "content", "content": private}},
                             allowed_key, HOST, True),
                            ("/responses", responses, allowed_key, HOST + ":443", True),
                            (f"/v1/engines/{MODEL}/completions", inline, allowed_key, HOST, True),
                            ("/chat/completions", chat, limited_key, HOST, False),
                            ("/responses", {**responses, "model": "unconfigured"}, allowed_key, HOST, False),
                            (f"/v1/engines/{MODEL}/completions", {**inline, "model": MODEL}, allowed_key, HOST, False),
                            ("/chat/completions", chat, allowed_key, "other.example.test", False),
                        ]:
                            forwarded.clear()
                            analyses.clear()
                            status, body = await asyncio.to_thread(post, route, payload, key, authority)
                            if allowed:
                                assert status == 200, (route, status, body[:300], log.read_text()[-2000:])
                                assert analyses == [DESTINATION]
                                assert len(forwarded) == 1
                                upstream_path, headers, data = forwarded[0]
                                assert upstream_path == route and private.encode() not in data and REVERSIBLE_TOKEN.encode() in data
                                assert headers["authorization"] == credential and "proxy-authorization" not in headers
                                assert headers["editor-version"] == "vscode/1.123.4" and headers["x-initiator"] == "user"
                                assert private.encode() in body and REVERSIBLE_TOKEN.encode() not in body
                            else:
                                assert status >= 400 and not forwarded and not analyses
                    finally:
                        proc.kill()
                        proc.wait(timeout=5)
                        service.shutdown()
                        thread.join(timeout=3)
        finally:
            await server.stop(0)
