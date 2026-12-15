"""Opt-in Copilot HTTP acceptance with the v1.8.0 controller and data plane."""

import asyncio
from contextlib import AsyncExitStack, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import threading

import grpc
import httpx
import pytest
import yaml

from agentgateway_extproc.config.settings import EngineSettings
from agentgateway_extproc.controllers.grpc_servicer import ExtProcServicer
from agentgateway_extproc.gen import ext_proc_pb2_grpc
from agentgateway_extproc.lib.engine.client import EngineClient
from studio_collector.sources import LlmSource
from tests.conftest import REVERSIBLE_TOKEN, engine_reply, mock_http_session
from helm import LINT_VALUES, render, resource
from test_accounting import port
from test_copilot_translation import GATEWAY, HERE, NAMESPACE, fixture_manifests
from test_streaming import HEADER, SHA256


HOST = "api.githubcopilot.com"
BUSINESS = "api.business.githubcopilot.com"
SUBSCRIPTION = "remote/github/copilot/subscription"
MODEL = "gpt-5-mini"
DESTINATION = f"remote/github/copilot/{MODEL}"
PROVIDER_TOKEN = "Bearer tid=fixture;exp=1:signature"
PROXY_KEY = "Basic Zml4dHVyZTphbGxvdw=="
TEXT = "Jane Doe"


@contextmanager
def postgres(directory):
    pgbin = Path(os.environ["POSTGRES_BIN"])
    env = {"HOME": str(directory), "PATH": os.defpath, "LC_ALL": "C"}
    pg_port = port()
    data = directory / "pgdata"
    subprocess.run([pgbin / "initdb", "-D", data, "-U", "fixture", "-E", "UTF8", "--no-locale"],
                   env=env, check=True, capture_output=True)
    control = [pgbin / "pg_ctl", "-D", data, "-w"]
    subprocess.run([*control, "-l", directory / "pg.log", "-o", f"-h 127.0.0.1 -p {pg_port} -k ''", "start"],
                   env=env, check=True, capture_output=True)
    try:
        yield f"postgresql://fixture@127.0.0.1:{pg_port}/postgres?sslmode=disable"
    finally:
        subprocess.run([*control, "-m", "fast", "stop"], env=env, check=True, capture_output=True)


def origin_tls(directory):
    key, csr, cert = (directory / name for name in ("origin.key", "origin.csr", "origin.crt"))
    ext = directory / "origin.ext"
    ext.write_text(f"subjectAltName=DNS:{HOST},DNS:{BUSINESS}\nextendedKeyUsage=serverAuth\n")
    subprocess.run(["openssl", "req", "-new", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-keyout", key, "-out", csr, "-subj", f"/CN={HOST}"], check=True, capture_output=True)
    subprocess.run(["openssl", "x509", "-req", "-in", csr, "-CA", directory / "ca.crt",
                    "-CAkey", directory / "key.pem", "-set_serial", "2", "-days", "1",
                    "-extfile", ext, "-out", cert], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return tls


def localize_peers(manifests, directory, peer, processor):
    """Replace network placement before translation. Preserve hostname, auth, grant and route policies."""
    for obj in manifests:
        kind, name = obj["kind"], obj["metadata"]["name"]
        if kind == "AgentgatewayBackend" and name == "infra-agentgateway-extauth-apikey-bridge-backend":
            obj["spec"]["static"] = {"host": "127.0.0.1", "port": peer}
        if kind == "AgentgatewayModel" and obj["spec"]["visibility"] == "Internal":
            policies = obj["spec"]["policies"]
            policies["tunnel"] = {"url": f"http://127.0.0.1:{peer}"}
            policies["tls"] = {"caCertificateRefs": [{"name": "fixture-root"}]}
        if kind == "Service" and name == "monitor-agentgateway-extproc-service":
            obj["spec"].update(clusterIP="127.0.0.5", selector={"fixture": "extproc"})
            obj["spec"]["ports"][0]["targetPort"] = processor
    manifests += [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "fixture-root", "namespace": NAMESPACE},
         "data": {"ca.crt": (directory / "ca.crt").read_text()}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "processor", "namespace": "monitor-agentgateway-extproc",
         "uid": "fixture-processor", "labels": {"fixture": "extproc"}},
         "spec": {"containers": [{"name": "processor", "image": "fixture"}]},
         "status": {"phase": "Running", "podIP": "127.0.0.1", "podIPs": [{"ip": "127.0.0.1"}],
                    "conditions": [{"type": "Ready", "status": "True"}]}},
    ]


async def wait_for(check, proc):
    for _ in range(300):
        assert proc.poll() is None, "fixture process stopped"
        if check():
            return
        await asyncio.sleep(.05)
    raise AssertionError("fixture did not become ready")


@contextmanager
def process(directory, name, args, extra_env):
    with (directory / f"{name}.log").open("w") as log:
        proc = subprocess.Popen(args, cwd=directory, stdout=log, stderr=log,
                                env={"HOME": str(directory), "PATH": os.defpath, **extra_env})
        try:
            yield proc
        finally:
            proc.kill()
            proc.wait()


async def check_accounting(admin, log, destination, model, transport):
    endpoint = f"http://127.0.0.1:{admin}"
    async with httpx.AsyncClient(trust_env=False) as reader:
        source = LlmSource(reader, endpoint)
        now = datetime.now(UTC)
        window = (now - timedelta(minutes=2), now + timedelta(minutes=1))
        for _ in range(40):
            rows = await source.collect(*window, {"agentgateway.user": "test-user"})
            if rows:
                break
            await asyncio.sleep(.05)
        row, = rows
        assert (row.requests, row.total_tokens, row.tokens_known) == (1, 5, 1)
        assert (row.dimensions.principal_id, row.dimensions.destination_id, row.dimensions.model) == (
            "test-user", destination, model)
        assert (row.dimensions.credential_id, row.dimensions.billing_classification,
                row.dimensions.transport, row.dimensions.requested_model, row.dimensions.resolved_model) == (
                    "test-key", "subscription", transport, model, model)
        assert not await source.collect(*window, {"agentgateway.user": "wrong-user"})
        response = await reader.post(endpoint + "/api/logs/search", json={"limit": 10, "includeAttributes": True})
        records = response.json()["logs"]
        record, = records
        usage = record["usage"]
        assert (usage["inputTokens"], usage["outputTokens"], usage["totalTokens"]) == (3, 2, 5)
        cost_known = record["attributes"]["fixture.has_cost_rates"] and record["cost"] is not None
        assert record["attributes"]["neurwerk.cost_known"] is cost_known
        assert row.cost_known == int(cost_known)
        captured = json.dumps(records) + log.read_text()
        assert not any(v in captured for v in (PROVIDER_TOKEN, PROXY_KEY, TEXT, REVERSIBLE_TOKEN, "/chat/completions"))


def messages_stream():
    events = [
        {"type": "message_start", "message": {
            "id": "msg_fixture", "model": "claude-sonnet-5-5", "type": "message", "role": "assistant",
            "content": [], "stop_reason": None, "usage": {"input_tokens": 3, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "name": "lookup", "id": "call_1", "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": json.dumps({"person": REVERSIBLE_TOKEN})}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]
    return "".join(f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in events).encode() + b"data: [DONE]\n\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["legacy", "json", "sse", "subscription", "responses", "messages"])
async def test_translated_chat(tmp_path, engine_reply, case):
    trace_format = case if case in {"json", "sse"} else None
    subscription = case in {"subscription", "responses", "messages"}
    streaming = case in {"sse", "messages"}
    destination = SUBSCRIPTION if subscription else DESTINATION
    host = BUSINESS if case in {"responses", "messages"} else HOST
    model = {"messages": "claude-sonnet-5.5", "responses": "gpt-responses-only"}.get(case, MODEL)
    endpoint = {"messages": "/v1/messages", "responses": "/responses"}.get(case, "/chat/completions")
    gateway = Path(os.environ["AGENTGATEWAY_BIN"]).resolve()
    assert hashlib.sha256(gateway.read_bytes()).hexdigest() == SHA256
    for required_port in (3128, 3129):
        with socket.socket() as reservation:
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reservation.bind(("0.0.0.0", required_port))
    values = yaml.safe_load((HERE / "controller/chat-values.yaml").read_text())
    if subscription:
        binding, = values["external-subscription-providers"]
        binding["profiles"].append("github-copilot-messages-v1")
        values["aiGateway"]["copilotProxy"]["inferenceHosts"].append(BUSINESS)
        binding["models"] = [{"name": SUBSCRIPTION},
                             {"name": "remote/github/copilot/fixed", "upstreamModel": "gemini-fixed",
                              "profiles": ["github-copilot-chat-v1"]}]
        values["authKeycloak"]["agentgatewayClientRoles"] += [
            f"model:{SUBSCRIPTION}:invoke", "model:remote/github/copilot/fixed:invoke"]
    if trace_format:
        binding, = values["external-subscription-providers"]
        binding["profiles"] = ["github-copilot-chat-v1"]
        binding["models"][0]["contentTracingEnabled"] = True
    rendered = render("agentgateway", values, value_files=(LINT_VALUES,))
    if subscription:
        access = resource(rendered, "ConfigMap", "agentgateway-access-catalog")
        published = yaml.safe_load(access["data"]["values.yaml"])["authKeycloak"]["agentgatewayPublishedRoles"]
        assert f"model:{SUBSCRIPTION}:invoke" not in published["llm"]
        assert "model:remote/github/copilot/fixed:invoke" in published["llm"]
    manifests = fixture_manifests(tmp_path, rendered)
    tls = origin_tls(tmp_path)
    client_tls = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    calls, scans, server_names = [], [], []
    tls.set_servername_callback(lambda sock, name, ctx: server_names.append(name))
    engine_online = True
    grants = ["llm:invoke", f"model:{destination}:invoke"]

    def analyze(request):
        if not engine_online:
            return httpx.Response(503)
        wire = json.loads(request.content)
        scans.append(wire["destination_model"])
        segments = wire["segments"]
        assert wire["scope"] == "request" and wire["text_pii_enabled"]
        reply = {k: v for k, v in engine_reply.items() if k != "request"}
        reply.update(api_version="v2", entity_counts={"PERSON": 1}, route_class="general",
                     segments=[{**s, "text": s["text"].replace(TEXT, REVERSIBLE_TOKEN)} for s in segments])
        reply["analysis"]["text_leaf_count"] = len(segments)
        reply["report"]["rows"][0].update(detected_count=1, transformed_count=1)
        return httpx.Response(200, json=reply)

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_CONNECT(self):
            assert self.path == f"{host}:443"
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            with tls.wrap_socket(self.connection, server_side=True) as secure:
                Peer(secure, self.client_address, self.server)
            self.close_connection = True

        def do_POST(self):
            if self.path == "/validate/proxy":
                self.send_response(200 if self.headers.get("proxy-authorization") == PROXY_KEY else 403)
                self.send_header("x-request-id", self.headers["x-request-id"])
                self.send_header(HEADER, json.dumps({"contract_version": 1, "principal_id": "test-user",
                                 "credential_kind": "personal", "credential_id": "test-key", "account_email": None,
                                 "permissions": grants}))
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers["content-length"]))
            calls.append((self.path, {k.lower(): v for k, v in self.headers.items()}, data))
            response = json.dumps({"id": "test", "object": "chat.completion", "created": 1, "model": MODEL,
                                   "choices": [{"index": 0, "message": {"role": "assistant", "content": REVERSIBLE_TOKEN + " provider-only-marker"},
                                                "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}).encode()
            if case == "responses":
                response = json.dumps({
                    "id": "resp-test", "object": "response", "model": model, "status": "completed", "created_at": 1,
                    "output": [{"id": "msg-test", "type": "message", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "text": REVERSIBLE_TOKEN, "annotations": []}]}],
                    "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                }).encode()
            if case == "messages":
                response = messages_stream()
            if trace_format == "sse":
                def event(text, finish):
                    frame = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                             "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": finish}]}
                    if finish:
                        frame["usage"] = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
                    return b"data: " + json.dumps(frame).encode() + b"\n\n"
                response = event(REVERSIBLE_TOKEN + " provider-", None) + event("only-marker", "stop") + b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("content-type", "text/event-stream" if streaming else "application/json")
            self.send_header("content-length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    def post(proxy_key, credential, path=endpoint, payload=None):
        conn = http.client.HTTPSConnection("127.0.0.1", 3128, context=client_tls, timeout=5,
                                           source_address=("127.0.0.2", 0))
        conn.set_tunnel(host, 443, headers={"Proxy-Authorization": proxy_key} if proxy_key else {})
        headers = {"Host": host, "Content-Type": "application/json", "Editor-Version": "vscode/1.123.4",
                   "X-Initiator": "user"}
        if credential:
            headers["Authorization"] = credential
        try:
            if payload is None:
                payload = {"model": MODEL, "messages": [{"role": "user", "content": TEXT}]}
                if case == "responses":
                    payload = {"model": model, "input": TEXT, "store": False}
                if case == "messages":
                    payload.update(model=model, max_tokens=128, thinking={"type": "adaptive"}, tools=[
                        {"name": "lookup", "input_schema": {"type": "object", "required": ["person"],
                         "properties": {"person": {"type": "string"}}}}])
                if streaming:
                    payload["stream"] = True
            conn.request("POST", path, json.dumps(payload), headers=headers)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    async with AsyncExitStack() as stack:
        session = await stack.enter_async_context(mock_http_session(transport=httpx.MockTransport(analyze)))
        omit_model = False

        class Processor(ExtProcServicer):
            async def Process(self, request_iterator, context):
                async for reply in super().Process(request_iterator, context):
                    if omit_model and reply.HasField("request_body"):
                        del reply.dynamic_metadata["neurwerk.request_context"]["resolved_model"]
                    yield reply

        processor = Processor(EngineClient(EngineSettings(base_url="https://engine.example.test"), session))
        server = grpc.aio.server()
        ext_proc_pb2_grpc.add_ExternalProcessorServicer_to_server(processor, server)
        processor_port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        stack.push_async_callback(server.stop, 0)
        peer = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Peer))
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        stack.callback(peer.shutdown)
        db = stack.enter_context(postgres(tmp_path))
        localize_peers(manifests, tmp_path, peer.server_port, processor_port)
        inputs, listener = tmp_path / "input.yaml", tmp_path / "ads.addr"
        inputs.write_text(yaml.safe_dump_all(manifests))
        controller = stack.enter_context(process(tmp_path, "controller", [os.environ["COPILOT_TRANSLATOR"], "-test.run=^TestTranslate$"], {
            "FIXTURE_MANIFESTS": str(inputs), "FIXTURE_OUTPUT": str(tmp_path / "snapshot"), "FIXTURE_XDS_LISTENER": str(listener),
        }))
        await wait_for(lambda: listener.exists() and listener.stat().st_size, controller)
        params = resource(rendered, "AgentgatewayParameters", GATEWAY)["spec"]
        raw = params["rawConfig"]
        exports = []
        if trace_format:
            from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc

            class Receiver(trace_service_pb2_grpc.TraceServiceServicer):
                async def Export(self, request, context):
                    exports.append(request)
                    return trace_service_pb2.ExportTraceServiceResponse()

            sink = grpc.aio.server()
            trace_service_pb2_grpc.add_TraceServiceServicer_to_server(Receiver(), sink)
            target = sink.add_insecure_port("127.0.0.1:0")
            await sink.start()
            stack.push_async_callback(sink.stop, 0)
            tracing = raw["frontendPolicies"]["tracing"]
            tracing["host"] = f"127.0.0.1:{target}"
            baseline = resource(rendered, "AgentgatewayParameters", "infra-agentgateway-parameters")
            fields = baseline["spec"]["rawConfig"]["config"]["tracing"]["fields"]["add"]
            for key in ("gen_ai.prompt", "gen_ai.completion"):
                tracing["attributes"]["fixture.baseline." + key] = fields[key]
        else:
            assert "tracing" not in raw["frontendPolicies"]
        admin = port()
        raw["config"].update(adminAddr=f"127.0.0.1:{admin}", statsAddr="off", readinessAddr="off",
                             xdsAddress="http://" + listener.read_text())
        raw["config"]["logging"]["database"]["url"] = db
        # Native log search exposes cost and usage but not the presence of the native rate table.
        raw["frontendPolicies"]["accessLog"]["database"]["add"]["fixture.has_cost_rates"] = "has(llm.costRates)"
        raw["frontendPolicies"]["networkAuthorization"]["rules"][0] = (
            raw["frontendPolicies"]["networkAuthorization"]["rules"][0].replace("100.64.0.9/32", "127.0.0.2/32")
        )
        config = tmp_path / "config.json"
        config.write_text(json.dumps(raw))
        proc = stack.enter_context(process(tmp_path, "gateway", [gateway, "-f", config], {
            "RUST_LOG": params["logging"]["level"], "NAMESPACE": NAMESPACE, "GATEWAY": GATEWAY,
        }))

        def accepting():
            with socket.socket() as sock:
                return sock.connect_ex(("127.0.0.1", 3128)) == 0
        await wait_for(accepting, proc)
        status, body = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN)
        assert status == 200 and scans == [destination] and len(calls) == 1
        path, headers, upstream = calls[0]
        assert path == endpoint and headers["host"] in {host, host + ":443"}
        assert set(server_names) == {host} and headers["authorization"] == PROVIDER_TOKEN
        assert json.loads(upstream)["model"] == model
        assert "proxy-authorization" not in headers and headers["x-initiator"] == "agent"
        assert headers["editor-version"].startswith("agentgateway/")
        assert TEXT.encode() not in upstream and REVERSIBLE_TOKEN.encode() in upstream
        assert TEXT.encode() in body and REVERSIBLE_TOKEN.encode() not in body
        if case == "messages":
            assert json.loads(upstream)["tools"][0]["name"] == "lookup"
            assert b"input_json_delta" in body and b"message_stop" in body
        if subscription:
            for proxy, provider in ((None, PROVIDER_TOKEN), (PROXY_KEY, None)):
                assert (await asyncio.to_thread(post, proxy, provider))[0] >= 400
            for denied in ("gemini-fixed", "remote/github/copilot/fixed", SUBSCRIPTION):
                payload = {"model": denied, "messages": [{"role": "user", "content": TEXT}]}
                assert (await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN, "/chat/completions", payload))[0] >= 400
            grants.append("model:remote/github/copilot/fixed:invoke")
            for path, content in (("/responses", {"input": TEXT}),
                                  ("/v1/messages", {"messages": [{"role": "user", "content": TEXT}],
                                                    "stream": True, "max_tokens": 32})):
                denied = {"model": "gemini-fixed", **content}
                assert (await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN, path, denied))[0] >= 400
            grants.remove(f"model:{SUBSCRIPTION}:invoke")
            assert (await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN))[0] >= 400
            grants.append(f"model:{SUBSCRIPTION}:invoke")
            assert scans == [destination] and len(calls) == 1
            omit_model = True
            assert (await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN))[0] >= 400
            assert len(scans) == 2 and len(calls) == 1
            omit_model = False
        engine_online = False
        assert (await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN))[0] >= 400
        assert len(calls) == 1
        if trace_format:
            def generations():
                return [span for batch in exports for resource_span in batch.resource_spans
                        for scope in resource_span.scope_spans for span in scope.spans
                        if any(attr.key == "gen_ai.prompt" for attr in span.attributes)]
            await wait_for(generations, proc)
            span, = generations()
            attrs = {a.key: a.value.string_value for a in span.attributes}
            for key in ("gen_ai.prompt", "gen_ai.completion"):
                assert attrs[key] == attrs["fixture.baseline." + key]
            assert REVERSIBLE_TOKEN in attrs["gen_ai.prompt"]
            assert json.loads(attrs["gen_ai.completion"]) == {
                "messages": [{"role": "assistant", "content": REVERSIBLE_TOKEN + " provider-only-marker"}],
                "tool_calls": None,
            }
            assert all(value.encode() not in batch.SerializeToString()
                       for batch in exports for value in (TEXT, PROVIDER_TOKEN, PROXY_KEY))
        await check_accounting(admin, tmp_path / "gateway.log", destination, model,
                               "sse" if streaming else "http")
