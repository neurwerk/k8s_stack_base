"""Opt-in Copilot acceptance with the v1.8.0 controller and data plane."""

import asyncio
from contextlib import AsyncExitStack, contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import threading

import grpc
import httpx
import pytest
import yaml

from agentgateway_extproc.config.client_profiles import ClientProfiles
from agentgateway_extproc.config.settings import EngineSettings, Settings, WebSocketSettings
from agentgateway_extproc.controllers import forward_proxy
from agentgateway_extproc.controllers.grpc_servicer import ExtProcServicer
from agentgateway_extproc.controllers.websocket import WebSocketListener
from agentgateway_extproc.gen import ext_proc_pb2_grpc
from agentgateway_extproc.lib.docling import DoclingClient
from agentgateway_extproc.lib.engine.client import EngineClient
from agentgateway_extproc.lib.http import create_session
from agentgateway_extproc.lib.notice.preferences import NoticePreferencesClient
from studio_collector.sources import LlmSource
from tests.conftest import REVERSIBLE_TOKEN, engine_reply, mock_http_session
from helm import LINT_VALUES, ROOT, render, resource
from test_accounting import port
from test_copilot_translation import GATEWAY, HERE, LOGIN, NAMESPACE, PROCESSOR_NS, enable_challenge, fixture_manifests
from test_streaming import HEADER, SHA256


HOST = "api.githubcopilot.com"
BUSINESS = "api.business.githubcopilot.com"
INDIVIDUAL = "api.individual.githubcopilot.com"
INLINE = "proxy.business.githubcopilot.com"
ENGINE = "gpt-41-copilot"
INLINE_PATH = f"/v1/engines/{ENGINE}/completions"
SIGN_IN = "api.github.com"
REJECTED_SNI = "private-session.example.org"
UNLISTED = "unlisted.example.org"
SUBSCRIPTION = "remote/github/copilot/subscription"
MODEL = "gpt-5-mini"
DESTINATION = f"remote/github/copilot/{MODEL}"
PROVIDER_TOKEN = "Bearer tid=fixture;exp=1:signature"
PROXY_KEY = "Basic Zml4dHVyZTphbGxvdw=="
TEXT = "Jane Doe"
DISCOVERY_BODY = b'{"data":[{"id":"fixture-model","name":"Fixture Model"}]}\n'
CODE_IDS = {"vscode-sessionid": "discard-session", "vscode-machineid": "discard-machine"}
VS_VERSIONS = {"editor-version": "VS/Lab/1.2.3", "editor-plugin-version": "copilot-vs-chat/4.5.6",
               "x-github-api-version": "2025-09-01"}
VS_IDS = {"x-client-session-id": "discard-session", "x-client-machine-id": "discard-machine",
          "editor-device-id": "discard-device"}
SDK = {"editor-version": "copilot/1.0.104-3", "copilot-integration-id": "visualstudio-chat",
       "x-github-api-version": "2026-08-01"}
OTHER = {"editor-version": "unfamiliar/2.0+build.7", "editor-plugin-version": "plugin/1.0-preview",
         "copilot-integration-id": "new-ide"}
SDK_METADATA = {name: "discard-" + name for name in (
    "copilot-harness-id", "x-agent-task-id", "x-github-repository-host", "x-github-repository-nwo",
    "x-interaction-id", "x-interaction-type", "x-stainless-helper-method",
)}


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
    ext.write_text(f"subjectAltName=DNS:{HOST},DNS:{BUSINESS},DNS:{LOGIN},DNS:{UNLISTED},DNS:{INLINE}\nextendedKeyUsage=serverAuth\n")
    subprocess.run(["openssl", "req", "-new", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-keyout", key, "-out", csr, "-subj", f"/CN={HOST}"], check=True, capture_output=True)
    subprocess.run(["openssl", "x509", "-req", "-in", csr, "-CA", directory / "ca.crt",
                    "-CAkey", directory / "key.pem", "-set_serial", "2", "-days", "1",
                    "-extfile", ext, "-out", cert], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return tls


def localize_peers(manifests, directory, peer, processor, origins, websocket):
    """Replace network placement before translation. Preserve hostname, auth, grant and route policies."""
    for obj in manifests:
        kind, name = obj["kind"], obj["metadata"]["name"]
        if kind == "AgentgatewayBackend" and name == "infra-agentgateway-extauth-apikey-bridge-backend":
            obj["spec"]["static"] = {"host": "127.0.0.1", "port": peer}
        if kind == "AgentgatewayBackend" and name.startswith("copilot-read-"):
            host = obj["spec"]["static"]["host"]
            obj["spec"]["static"] = {"host": "127.0.0.1", "port": origins[host]}
            del obj["spec"]["policies"]["tls"]
        if kind == "AgentgatewayBackend" and name == "public-passthrough":
            obj["spec"] = {"static": {"host": "127.0.0.1", "port": origins[LOGIN]}}
        if kind == "AgentgatewayBackend" and "ai" in obj["spec"]:
            policies = obj["spec"]["policies"]
            policies["tunnel"] = {"url": f"http://127.0.0.1:{peer}"}
            policies["tls"]["caCertificateRefs"] = [{"name": "fixture-root"}]
        if kind == "AgentgatewayModel" and obj["spec"]["visibility"] == "Internal":
            policies = obj["spec"]["policies"]
            policies["tunnel"] = {"url": f"http://127.0.0.1:{peer}"}
            policies["tls"] = {"caCertificateRefs": [{"name": "fixture-root"}]}
        if kind == "Service" and name == "monitor-agentgateway-extproc-service":
            obj["spec"].update(clusterIP="127.0.0.5", selector={"fixture": "extproc"})
            obj["spec"]["ports"][0]["targetPort"] = processor
            obj["spec"]["ports"][1]["targetPort"] = websocket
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


async def check_accounting(admin, log, destination, model, transport, tokens=(3, 2, 5), *, failure=None):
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
        assert (row.requests, row.total_tokens, row.tokens_known) == (1, tokens[2] if tokens else 0, int(tokens is not None))
        assert row.errors == int(failure is not None)
        assert (row.dimensions.principal_id, row.dimensions.destination_id, row.dimensions.model) == (
            "test-user", destination, model)
        assert (row.dimensions.credential_id, row.dimensions.billing_classification,
                row.dimensions.transport, row.dimensions.requested_model, row.dimensions.resolved_model) == (
                    "test-key", "subscription", transport, model, model)
        assert not await source.collect(*window, {"agentgateway.user": "wrong-user"})
        response = await reader.post(endpoint + "/api/logs/search", json={"limit": 10, "includeAttributes": True})
        records = response.json()["logs"]
        record, = records
        assert record["hasPayload"] is False and not record["promptPreview"]
        usage = record["usage"]
        assert (usage["inputTokens"], usage["outputTokens"], usage["totalTokens"]) == (tokens or (None, None, None))
        attrs = record["attributes"]
        assert attrs["neurwerk.token_usage_known"] is (tokens is not None)
        assert attrs["neurwerk.dispatch_attempted"] is True
        assert attrs["neurwerk.request_text_inspection"] == "scanned"
        if model == ENGINE:
            assert record["genAi"]["requestModel"] == ""
            assert row.dimensions.protocol_profile == "github-copilot-inline-v1"
            assert row.dimensions.binding_id == "copilot-inline"
        if failure == "inline_error":
            assert record["httpStatus"] == 503 and not record.get("error")
            assert attrs["neurwerk.request_outcome"] == "http_error"
        elif failure:
            assert record.get("httpStatus") is None and record["error"] == "client disconnected before response"
            assert attrs["neurwerk.request_outcome"] == "gateway_error"
            if model != ENGINE:
                profile = "responses" if failure.startswith("responses") else "chat"
                assert row.dimensions.protocol_profile == f"github-copilot-{profile}-v1"
                assert row.dimensions.binding_id == "copilot-chat"
            assert row.dimensions.provider_credential_source == "override"
            assert row.dimensions.credential_kind == "personal"
            assert row.dimensions.entry_mode == "forward_proxy"
            assert row.dimensions.policy_revision == attrs["neurwerk.policy_revision"]
            assert await source.collect(*window, {"agentgateway.user": "test-user",
                                                  "neurwerk.request_id": attrs["neurwerk.request_id"]}) == [row]
        cost_known = tokens is not None and record["attributes"]["fixture.has_cost_rates"] and record["cost"] is not None
        assert record["attributes"]["neurwerk.cost_known"] is cost_known
        assert row.cost_known == int(cost_known)
        stdout = log.read_text()
        assert "test-user" not in stdout and "test-key" not in stdout
        captured = json.dumps(records) + stdout
        assert not any(v in captured for v in (PROVIDER_TOKEN, PROXY_KEY, TEXT, REVERSIBLE_TOKEN,
                                                "/chat/completions", "login-cookie", "/login-private", *VS_IDS.values(),
                                                REJECTED_SNI, UNLISTED, "private-provider-detail", INLINE_PATH, *SDK_METADATA.values()))


def inline_payload(value):
    return {"prompt": "pre", "suffix": "end", "extra": {"language": "csharp", "context": ["other", value]},
            "max_tokens": 64, "temperature": 0.1, "top_p": 1, "n": 1, "stop": ["\n"],
            "nwo": "org/repo", "stream": True}


def inline_stream(tokens):
    def frame(text, finish=None):
        data = {"object": "text_completion", "model": ENGINE,
                "choices": [{"index": 0, "text": text, "finish_reason": finish}]}
        if finish and tokens is not None:
            data["usage"] = dict(zip(("prompt_tokens", "completion_tokens", "total_tokens"), tokens))
        return b"data: " + json.dumps(data).encode() + b"\n\n"

    return (frame(REVERSIBLE_TOKEN[:5]) + frame(REVERSIBLE_TOKEN[5:] + " ready"),
            frame("", "stop") + b"data: [DONE]\n\n")


def messages_stream():
    text = [
        {"type": "message_start", "message": {
            "id": "msg_fixture", "model": "claude-sonnet-5-5", "type": "message", "role": "assistant",
            "content": [], "stop_reason": None, "usage": {"input_tokens": 3, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
        *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}}
          for part in (REVERSIBLE_TOKEN[:9], REVERSIBLE_TOKEN[9:])),
        {"type": "content_block_stop", "index": 0},
    ]
    tool = [
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "name": "lookup", "id": "call_1", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": json.dumps({"person": REVERSIBLE_TOKEN})}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]

    def frames(events):
        return "".join(f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in events).encode()

    return frames(text), frames(tool) + b"event: message\ndata: [DONE]\n\n"


def connect_on_socket(sock, host, key):
    header = f"Proxy-Authorization: {key}\r\n" if key else ""
    sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n{header}\r\n".encode())
    with http.client.HTTPResponse(sock, method="CONNECT") as reply:
        reply.begin()
        if reply.status == 407:
            assert reply.getheader("Proxy-Authenticate").startswith("Basic ")
            assert reply.read() == b"" and not reply.will_close
        return reply.status


@contextmanager
def challenged_connection(tls, host, *, server_name=None):
    with socket.create_connection(("127.0.0.1", 3128), 5, ("127.0.0.2", 0)) as sock:
        for key, status in [(None, 407), ("Basic d3Jvbmc6a2V5", 407), (PROXY_KEY, 200)]:
            assert connect_on_socket(sock, host, key) == status
        conn = http.client.HTTPConnection(host, 443, timeout=5)
        conn.auto_open = False
        conn.sock = tls.wrap_socket(sock, server_hostname=server_name or host)
        try:
            yield conn
        finally:
            conn.close()


def check_login(tls, reads):
    for host in (LOGIN, UNLISTED):
        conn = http.client.HTTPSConnection("127.0.0.1", 3128, context=tls, timeout=5,
                                           source_address=("127.0.0.2", 0))
        conn.set_tunnel(host, 443, headers={"Proxy-Authorization": PROXY_KEY})
        try:
            conn.request("GET", "/login-private", headers={"Host": host, "Cookie": "login-cookie"})
            reply = conn.getresponse()
            assert reply.status == 200 and not reply.read()
            assert reads == [(LOGIN, "/login-private", [("accept-encoding", "identity"), ("cookie", "login-cookie"), ("host", host)])]
            reads.clear()
        finally:
            conn.close()
    for host in ("blocked.example.org", "denied.invalid", "api.enterprise.githubcopilot.com",
                 "api.openai.com", "api.deepseek.com"):
        with socket.create_connection(("127.0.0.1", 3128), 5, ("127.0.0.2", 0)) as sock:
            assert connect_on_socket(sock, host, PROXY_KEY) == 403
    with socket.create_connection(("127.0.0.1", 3128), 5, ("127.0.0.2", 0)) as sock:
        assert connect_on_socket(sock, LOGIN, PROXY_KEY) == 200
        try:
            with tls.wrap_socket(sock, server_hostname=REJECTED_SNI):
                raise AssertionError("unapproved SNI completed TLS")
        except (ConnectionResetError, ssl.SSLEOFError):
            pass


def check_tunnel_logs(events):
    """Pass actual access log fields through the deployed Lua classifier and index projection."""
    for warn in (True, False):
        config = {"reviewedHosts": [LOGIN], "enabled": True, "warnOnUnknownHosts": warn}
        result = render("fluent-bit", {"aiGateway": {"publicPassthrough": config}})
        script = resource(result, "ConfigMap", "monitor-fluent-bit-application-errors")["data"]["application-errors.lua"]
        for event in events:
            host = event.get("tls.sni")
            level = "WARNING" if warn and host is None else "INFO"
            script += f"""
do
    local record = {{
        log = {json.dumps(json.dumps(event))},
        application = {{public_tunnel = true, level = {json.dumps(event['level'])}, ["tls.sni"] = {json.dumps(host) if host else 'nil'}}},
        kubernetes = {{namespace_name = "infra-agentgateway", container_name = "agentgateway",
                      pod_name = "copilot-forward-proxy-fixture"}},
    }}
    local _, ts, classified = application_error("kube", os.time(), record)
    local _, _, indexed = opensearch_record("kube", ts, classified)
    assert(indexed.stack_log.level == "{level}")
    assert(indexed.stack_log.tunnel_host == {json.dumps(host) if host else 'nil'})
    assert(not indexed.log:find("{UNLISTED}", 1, true))
end
"""
        subprocess.run(["lua", "-"], input=script, text=True, check=True, capture_output=True)


def discovery_read(host=BUSINESS, path="/models", credential=PROVIDER_TOKEN, **hints):
    headers = {"host": host, "authorization": credential, "accept": "application/json",
               "user-agent": "Neurwerk-Copilot-Proxy", **hints}
    return host, path, sorted(headers.items())


def check_discovery(tls, reads, identity):
    vs = VS_VERSIONS
    code = {"editor-version": "vscode/1.123.4", "copilot-integration-id": "vscode-chat"}
    session = ("x-client-session-id", VS_IDS["x-client-session-id"])

    def get(conn, hints, *extra, path="/models", credential=PROVIDER_TOKEN):
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", conn.host)
        conn.putheader("Authorization", credential)
        for key, value in [*hints.items(), *extra]:
            conn.putheader(key, value)
        conn.endheaders()
        response = conn.getresponse()
        body = response.read()
        if response.status == 200:
            assert body == DISCOVERY_BODY
        return response.status

    for hints, discard, field in [(vs, VS_IDS, "principal_id"), (code, CODE_IDS, "credential_id")]:
        with challenged_connection(tls, BUSINESS) as conn:
            assert get(conn, hints, *discard.items(), ("traceparent", "discard")) == 200
            assert reads == [discovery_read(**hints)]
            reads.clear()
            original = identity[field]
            identity[field] = "changed"
            try:
                assert get(conn, hints) == 403
            finally:
                identity[field] = original
            assert not reads
    with challenged_connection(tls, BUSINESS) as conn:
        for hints in (SDK, SDK | {"editor-version": "copilot/2.100.0-preview.9"}, OTHER,
                      vs | {"copilot-integration-id": "vscode-chat"}, code, {}):
            assert get(conn, hints, session, ("x-unknown-context", "discard"), *SDK_METADATA.items()) == 200
            assert reads == [discovery_read(**hints)]
            reads.clear()
    for extra in [[session, session], [(session[0], "x" * 513)], [("editor-version", "editor/1 private")],
                  [("editor-version", "a/1"), ("Editor-Version", "b/2")], [("x-github-api-version", "bad")],
                  [("x-neurwerk-private", "bad")], [("x-api-key", "second-credential")]]:
        with challenged_connection(tls, BUSINESS) as conn:
            assert get(conn, {}, *extra) == 403 and not reads
    for host, path, credential in [(SIGN_IN, "/copilot_internal/user", "token fixture"),
                                   (INDIVIDUAL, "/models", PROVIDER_TOKEN)]:
        with challenged_connection(tls, host) as conn:
            assert get(conn, code, ("vscode-sessionid", "discard"), path=path, credential=credential) == 200
            assert reads == [discovery_read(host, path, credential, **code)]
            reads.clear()
            assert get(conn, code, session, path=path, credential=credential) == 200
            assert reads == [discovery_read(host, path, credential, **code)]
            reads.clear()


def check_upgrade(tls, accepted):
    """Observe the wire status and the real processor's provider header projection."""
    upgrade = {"Authorization": PROVIDER_TOKEN, "Upgrade": "websocket", "Connection": "Upgrade",
               "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
    for hints in (SDK, SDK | {"editor-version": "copilot/2.7.11-4"}, OTHER):
        with challenged_connection(tls, BUSINESS) as conn:
            metadata = SDK_METADATA | VS_IDS | CODE_IDS | {"x-new": "a" * 512}
            conn.request("GET", "/responses", headers=upgrade | hints | metadata)
            reply = conn.getresponse()
            assert reply.status == 101 and reply.getheader("Sec-WebSocket-Accept") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
            assert accepted.pop() == (BUSINESS, "/responses", {"Authorization": PROVIDER_TOKEN, **hints})
    for invalid in ({"x-new": "a" * 513}, {"x-neurwerk-private": "bad"}, {"x-agentgateway-extra": "bad"},
                    {"sec-websocket-protocol": "unsupported"}, {"x-api-key": "second-credential"}):
        with challenged_connection(tls, BUSINESS) as conn:
            conn.request("GET", "/responses", headers=upgrade | SDK | invalid)
            assert conn.getresponse().status == 403 and not accepted


def check_inner_authority(tls, reads):
    """Vary SNI, request target and Host independently after a successful CONNECT."""
    for sni, target, authority, allowed in [
        (BUSINESS, "/models", BUSINESS, True),
        (HOST, "/models", BUSINESS, False),
        (BUSINESS, "/models", HOST, False),
        (BUSINESS, f"https://{BUSINESS}/models", BUSINESS, True),
        (BUSINESS, f"https://{HOST}/models", BUSINESS, False),
        # RFC 9112 §3.2.2: an absolute target supplies the effective authority.
        (BUSINESS, f"https://{BUSINESS}/models", HOST, True),
    ]:
        with challenged_connection(tls, BUSINESS, server_name=sni) as conn:
            conn.request("GET", target, headers={"Host": authority, "Authorization": PROVIDER_TOKEN})
            reply = conn.getresponse()
            reply.read()
            assert reply.status in ((200,) if allowed else (400, 403, 404, 421)), (sni, target, authority)
            assert reads == ([discovery_read()] if allowed else []), (sni, target, authority)
            reads.clear()
    with challenged_connection(tls, BUSINESS) as conn:
        conn.putrequest("GET", f"https://{BUSINESS}/models", skip_host=True)
        conn.putheader("Host", BUSINESS)
        conn.putheader("Host", HOST)
        conn.putheader("Authorization", PROVIDER_TOKEN)
        conn.endheaders()
        reply = conn.getresponse()
        reply.read()
        assert reply.status == 400 and not reads


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["legacy", "json", "sse", "subscription", "responses", "messages", "no_clients",
                                  "inline", "inline_zero", "inline_unknown", "inline_error", "inline_cancel",
                                  "inline_connect_cancel", "responses_cancel", "responses_connect_cancel", "fixed_cancel"])
async def test_translated_chat(tmp_path, engine_reply, case, monkeypatch):
    chart = ROOT / "charts/agentgateway"
    no_clients = case == "no_clients"
    if no_clients:
        chart = Path(shutil.copytree(chart, tmp_path / "agentgateway"))
        provider = chart / "catalog/providers/github-copilot.yaml"
        provider.write_text(yaml.safe_dump(yaml.safe_load(provider.read_text()) | {"clients": []}))
        case = "messages"
    trace_format = case if case in {"json", "sse"} else None
    cancel = case.endswith("_cancel")
    connect_cancel = case.endswith("_connect_cancel")
    responses = case.startswith("responses")
    subscription = responses or case in {"subscription", "messages"}
    inline = case.startswith("inline")
    tokens = {"inline_zero": (0, 0, 0), "inline_unknown": None}.get(case, (3, 2, 5))
    streaming = inline or case in {"sse", "messages"}
    destination = SUBSCRIPTION if subscription else DESTINATION
    host = BUSINESS if responses or case == "messages" else HOST
    model = "gpt-responses-only" if responses else "claude-sonnet-5.5" if case == "messages" else MODEL
    endpoint = "/responses" if responses else "/v1/messages" if case == "messages" else "/chat/completions"
    if inline:
        host, model, destination, endpoint = INLINE, ENGINE, f"remote/github/copilot/{ENGINE}", INLINE_PATH
    gateway = Path(os.environ["AGENTGATEWAY_BIN"]).resolve()
    assert hashlib.sha256(gateway.read_bytes()).hexdigest() == SHA256
    challenge = inline or cancel or case == "messages"
    for required_port in ((3128, 3129, 3130) if challenge else (3128, 3129)):
        with socket.socket() as reservation:
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reservation.bind(("0.0.0.0", required_port))
    values = yaml.safe_load((HERE / "controller/chat-values.yaml").read_text())
    if challenge:
        enable_challenge(values)
        values["aiGateway"]["publicPassthrough"]["blockedHosts"] = ["blocked.example.org"]
        values["external-subscription-providers"][0]["websocket"] = True
        values["aiGateway"]["copilotProxy"]["inferenceHosts"].append(INDIVIDUAL)
    if subscription or inline:
        binding, = values["external-subscription-providers"]
        binding["profiles"].append("github-copilot-messages-v1")
        values["aiGateway"]["copilotProxy"]["inferenceHosts"].append(BUSINESS)
        binding["models"] = [{"name": SUBSCRIPTION},
                             {"name": "remote/github/copilot/fixed", "upstreamModel": "gemini-fixed",
                              "profiles": ["github-copilot-chat-v1"]}]
        values["authKeycloak"]["agentgatewayClientRoles"] += [
            f"model:{SUBSCRIPTION}:invoke", "model:remote/github/copilot/fixed:invoke"]
    if inline:
        values["aiGateway"]["copilotProxy"]["inferenceHosts"].append(INLINE)
        values["external-subscription-providers"].append(yaml.safe_load((HERE / "controller/inline-binding.yaml").read_text()))
        values["authKeycloak"]["agentgatewayClientRoles"].append(f"model:{destination}:invoke")
    if trace_format:
        binding, = values["external-subscription-providers"]
        binding["profiles"] = ["github-copilot-chat-v1"]
        binding["models"][0]["contentTracingEnabled"] = True
    rendered = render(chart, values, value_files=(LINT_VALUES,))
    if subscription:
        access = resource(rendered, "ConfigMap", "agentgateway-access-catalog")
        published = yaml.safe_load(access["data"]["values.yaml"])["authKeycloak"]["agentgatewayPublishedRoles"]
        assert f"model:{SUBSCRIPTION}:invoke" not in published["llm"]
        assert "model:remote/github/copilot/fixed:invoke" in published["llm"]
    manifests = fixture_manifests(tmp_path, rendered)
    tls = origin_tls(tmp_path)
    client_tls = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    calls, scans, server_names, reads = [], [], [], []
    tls.set_servername_callback(lambda sock, name, ctx: server_names.append(name))
    engine_online = True
    block = False
    revoked = False
    restored = threading.Event()
    dispatched = threading.Event()
    disconnected = threading.Event()
    release_connect = threading.Event()
    scanned = threading.Event()
    scan_cancelled = threading.Event()
    hold_scan = False
    grants = ["llm:invoke", f"model:{destination}:invoke"]
    if inline:
        grants.append(f"model:{SUBSCRIPTION}:invoke")
    identity = {"contract_version": 1, "principal_id": "test-user", "credential_kind": "personal",
                "credential_id": "test-key", "account_email": None, "groups": [], "permissions": grants}

    def analyze(request):
        if not engine_online:
            return httpx.Response(503)
        wire = json.loads(request.content)
        scans.append(wire["destination_model"])
        segments = wire["segments"]
        assert wire["scope"] == "request" and wire["text_pii_enabled"]
        reply = deepcopy(engine_reply)
        del reply["request"]
        reply.update(api_version="v2", entity_counts={"PERSON": 1}, route_class="general",
                     segments=[{**s, "text": s["text"].replace(TEXT, REVERSIBLE_TOKEN)} for s in segments])
        reply["analysis"]["text_leaf_count"] = len(segments)
        reply["report"]["rows"][0].update(detected_count=1, transformed_count=1)
        if block:
            reply.update(decision="block", applied_actions=["block"], remote_allowed=False,
                         route_class=None, segments=None, reversal={})
            reply["report"]["rows"][0].update(action="block", transformed_count=0, unique_transformed_count=0)
        return httpx.Response(200, json=reply)

    class Peer(BaseHTTPRequestHandler):
        # Discovery revalidates the next request on the same connection.
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_CONNECT(self):
            assert self.path == f"{host}:443"
            if connect_cancel:
                # Outbound attempt, but neither a TLS session nor a provider POST.
                dispatched.set()
                assert release_connect.wait(8)
                self.close_connection = True
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            with tls.wrap_socket(self.connection, server_side=True) as secure:
                Peer(secure, self.client_address, self.server)
            self.close_connection = True

        def do_GET(self):
            body = b""
            if self.path == "/validate/proxy":
                valid = not revoked and self.headers.get_all("proxy-authorization") == [PROXY_KEY]
                self.send_response(200 if valid else 401)
                self.send_header("x-request-id", self.headers["x-request-id"])
                if valid:
                    self.send_header(HEADER, json.dumps(identity))
                    if self.headers.get("x-neurwerk-ws-check") == "1":
                        self.send_header("x-neurwerk-ws-proof", f"{int(datetime.now(UTC).timestamp()) + 600}." + "a" * 64)
            else:
                reads.append((self.server.origin, self.path, sorted((k.lower(), v) for k, v in self.headers.items())))
                self.send_response(200)
                if self.server.origin != LOGIN:
                    self.send_header("content-type", "application/json")
                    body = DISCOVERY_BODY
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/validate/proxy":
                return self.do_GET()
            data = self.rfile.read(int(self.headers["content-length"]))
            calls.append((self.path, [(k.lower(), v) for k, v in self.headers.items()], data))
            if cancel:
                # The client closes only after the provider has received the masked request.
                self.connection.settimeout(8)
                dispatched.set()
                if self.rfile.read(1) == b"":
                    disconnected.set()
                self.close_connection = True
                return
            if case == "inline_error":
                response = b'{"detail":"private-provider-detail"}'
                self.send_response(503)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
                return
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
            prefix = b""
            if case == "messages":
                prefix, response = messages_stream()
            if inline:
                prefix, response = inline_stream(tokens)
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
            self.send_header("content-length", str(len(prefix) + len(response)))
            self.end_headers()
            if prefix:
                self.wfile.write(prefix)
                self.wfile.flush()
                if not restored.wait(8):
                    self.close_connection = True
                    return
            self.wfile.write(response)

    def challenged_post(path=endpoint, payload=None, *, origin=host, credential=PROVIDER_TOKEN):
        with challenged_connection(client_tls, origin) as conn:
            headers = {"Content-Type": "application/json", "Authorization": credential, **VS_VERSIONS, **VS_IDS}
            if not inline:
                headers["X-Initiator"] = "user"
                text = TEXT + " held" if hold_scan else TEXT
                content = {"input": text, "store": False} if responses else {"messages": [{"role": "user", "content": text}]}
                payload = {"model": model, "stream": True, **content}
            conn.request("POST", path, json.dumps(payload or inline_payload(TEXT)), headers)
            if hold_scan:
                assert scanned.wait(5)
                conn.close()
                assert scan_cancelled.wait(5)
                return None, b""
            if cancel:
                assert dispatched.wait(5)
                conn.close()
                if not connect_cancel:
                    assert disconnected.wait(5)
                return None, b""
            reply = conn.getresponse()
            if reply.status != 200:
                return reply.status, reply.read()
            chunks = []
            while line := reply.readline():
                if line == b"data: [DONE]\n":
                    break
                if line.startswith(b"data: "):
                    choice, = json.loads(line[6:])["choices"]
                    chunks.append(choice)
                    if TEXT in choice["text"] and not choice["finish_reason"]:
                        restored.set()
            assert line == b"data: [DONE]\n" and reply.read() == b"\n" and restored.is_set()
            assert chunks[-1]["finish_reason"] == "stop"
            assert "".join(c["text"] for c in chunks) == TEXT + " ready"
            return reply.status, json.dumps(chunks).encode()

    def post(proxy_key, credential, path=endpoint, payload=None, *, revoke_after=False, origin=host):
        nonlocal revoked
        if challenge and not proxy_key:
            with socket.create_connection(("127.0.0.1", 3128), 5, ("127.0.0.2", 0)) as sock:
                return connect_on_socket(sock, origin, None), b""
        conn = http.client.HTTPSConnection("127.0.0.1", 3128, context=client_tls, timeout=5,
                                           source_address=("127.0.0.2", 0))
        conn.set_tunnel(origin, 443, headers={"Proxy-Authorization": proxy_key} if proxy_key else {})
        headers = {"Host": origin, "Content-Type": "application/json", "X-Initiator": "user"}
        if case == "messages":
            headers.update(VS_VERSIONS | VS_IDS)
        else:
            headers.update({"Editor-Version": "vscode/1.123.4", "Editor-Plugin-Version": "copilot-chat/1.2.3"})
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
            data = json.dumps(payload)
            conn.request("POST", path, data, headers=headers)
            response = conn.getresponse()
            prefix = bytearray()
            if case == "messages" and response.status == 200:
                while line := response.readline():
                    prefix.extend(line)
                    if line.startswith(b"data: ") and TEXT in json.loads(line[6:]).get("delta", {}).get("text", ""):
                        restored.set()
                        break
                assert restored.is_set()
            body = bytes(prefix) + response.read()
            if revoke_after:
                assert response.status == 200 and not response.will_close
                conn.auto_open = False
                revoked = True
                try:
                    conn.request("POST", path, data, headers=headers)
                    denied = conn.getresponse()
                    denied.read()
                    assert denied.status == 401
                finally:
                    revoked = False
            return response.status, body
        finally:
            conn.close()

    async with AsyncExitStack() as stack:
        session = await stack.enter_async_context(mock_http_session(transport=httpx.MockTransport(analyze)))
        omit_model = False
        substitute_model = None

        class Processor(ExtProcServicer):
            async def Process(self, request_iterator, context):
                async for reply in super().Process(request_iterator, context):
                    if omit_model and reply.HasField("request_body"):
                        del reply.dynamic_metadata["neurwerk.request_context"]["resolved_model"]
                    if substitute_model and reply.HasField("request_body"):
                        facts = reply.dynamic_metadata["neurwerk.request_context"]
                        assert facts["request_text_inspection"] == "scanned" and facts["destination_id"] == SUBSCRIPTION
                        facts["requested_model"] = facts["resolved_model"] = substitute_model
                    if hold_scan and reply.HasField("request_body"):
                        assert reply.dynamic_metadata["neurwerk.request_context"]["request_text_inspection"] == "scanned"
                        scanned.set()
                        try:
                            await asyncio.wait_for(asyncio.Event().wait(), 8)
                        except asyncio.CancelledError:
                            scan_cancelled.set()
                            raise
                    yield reply

        projection = resource(rendered, "ConfigMap", PROCESSOR_NS + "-websocket")["data"]
        if no_clients:
            assert json.loads(projection["clients.json"])["clients"] == []
        settings = Settings() if case == "legacy" else Settings(
            client_profiles=ClientProfiles.model_validate_json(projection["clients.json"]),
            client_policy_revision=json.loads(projection["bindings.json"])["policy_revision"],
        )
        engine = EngineClient(EngineSettings(base_url="https://engine.example.test"), session)
        processor = Processor(engine, settings)
        server = grpc.aio.server()
        ext_proc_pb2_grpc.add_ExternalProcessorServicer_to_server(processor, server)
        processor_port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        stack.push_async_callback(server.stop, 0)
        peer = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Peer))
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        stack.callback(peer.shutdown)
        # Distinct listener ports identify the actual destination independently of the forwarded Host.
        origins = {}
        for origin in (HOST, BUSINESS, INDIVIDUAL, SIGN_IN, LOGIN, INLINE):
            listener = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Peer))
            listener.origin = origin
            origins[origin] = listener.server_port
            if origin == LOGIN:
                listener.socket = tls.wrap_socket(listener.socket, server_side=True)
            threading.Thread(target=listener.serve_forever, args=(.05,), daemon=True).start()
            stack.callback(listener.shutdown)
        if challenge:
            bindings = tmp_path / "bindings.json"
            bindings.write_text(projection["bindings.json"])
            ws = WebSocketSettings(enabled=True, bindings_file=str(bindings), port=port(),
                                   gateway_url=f"ws://127.0.0.1:{peer.server_port}")
            listener = WebSocketListener(settings.model_copy(update={"websocket": ws}), engine,
                                         DoclingClient(settings.docling), NoticePreferencesClient(settings.notice_preferences))
            accepted = []
            admit = listener.admission.accept

            async def observe(request):
                result = await admit(request)
                accepted.append((result.envelope.request_context.upstream_authority, result.path, result.headers))
                return result

            monkeypatch.setattr(listener.admission, "accept", observe)
            stack.push_async_callback(listener.close)
            await listener.start()
            monkeypatch.setattr(forward_proxy, "_BRIDGE", f"http://127.0.0.1:{peer.server_port}/validate/proxy")
            policy = resource(rendered, "ConfigMap", "forward-proxy-policy")["data"]["destinations.json"]
            pool = await stack.enter_async_context(create_session(5, auto_decompress=False))
            proxy = forward_proxy.ForwardProxy(forward_proxy.TunnelPolicy.model_validate_json(policy), pool)
            stack.push_async_callback(proxy.close)
            await stack.enter_async_context(await asyncio.start_server(proxy.accept, "127.0.0.1", 3130))
        db = stack.enter_context(postgres(tmp_path))
        localize_peers(manifests, tmp_path, peer.server_port, processor_port, origins, ws.port if challenge else 9001)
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
            "RUST_LOG": params["logging"]["level"], "LOG_FORMAT": params["logging"]["format"],
            "NAMESPACE": NAMESPACE, "GATEWAY": GATEWAY,
        }))

        def accepting():
            with socket.socket() as sock:
                return sock.connect_ex(("127.0.0.1", 3128)) == 0
        await wait_for(accepting, proc)
        if inline:
            def discover_inline():
                with challenged_connection(client_tls, INLINE) as conn:
                    conn.request("GET", "/models", headers={"Authorization": PROVIDER_TOKEN})
                    reply = conn.getresponse()
                    assert reply.status == 200 and reply.read() == DISCOVERY_BODY
                    assert reads == [discovery_read(INLINE)]

            await asyncio.to_thread(discover_inline)
        elif challenge and not cancel:
            await asyncio.to_thread(check_login, client_tls, reads)
            assert server_names == [LOGIN, UNLISTED]
            server_names.clear()

            def public_events():
                return [json.loads(line) for line in (tmp_path / "gateway.log").read_text().splitlines()
                        if line.startswith("{") and '"public_tunnel"' in line]

            await wait_for(lambda: len(public_events()) >= 3, proc)
            events = public_events()
            assert sorted(event["level"] for event in events) == ["error", "info", "info"]
            assert [event.get("tls.sni") for event in events].count(LOGIN) == 2
            for event in events:
                assert event["public_tunnel"] is True and event.get("tls.sni") in (None, LOGIN)
                assert not {"agentgateway.user", "agentgateway.session", "connection.id", "request.id",
                            "src.addr", "endpoint", "error", "reason"} & event.keys()
            check_tunnel_logs(events)
            await asyncio.to_thread(check_discovery, client_tls, reads, identity)
            await asyncio.to_thread(check_upgrade, client_tls, accepted)
            status, _ = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN, origin=INDIVIDUAL)
            assert status == 404 and not reads and not calls and not scans

        if case == "responses_cancel":
            # A completed scan held inside the processor is not an outbound attempt.
            hold_scan = True
            assert await asyncio.to_thread(challenged_post) == (None, b"")
            hold_scan = False
            assert scans == [destination] and not calls and not server_names
        if inline or cancel:
            status, body = await asyncio.to_thread(challenged_post)
            if connect_cancel:
                try:
                    await check_accounting(admin, tmp_path / "gateway.log", destination, model, None, None, failure=case)
                    assert status is None and scans == [destination] and not calls and not server_names
                finally:
                    release_connect.set()
                return
        else:
            status, body = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN, revoke_after=challenge)
        assert scans == [destination] * (2 if case == "responses_cancel" else 1) and len(calls) == 1
        path, fields, upstream = calls[0]
        headers = dict(fields)
        assert len(headers) == len(fields)
        assert path == endpoint and headers["host"] in {host, host + ":443"}
        assert set(server_names) == {host} and headers["authorization"] == PROVIDER_TOKEN
        assert not {"proxy-authorization", "x-neurwerk-tunnel", "x-agentgateway-auth-context"} & headers.keys()
        if inline:
            assert json.loads(upstream) == inline_payload(REVERSIBLE_TOKEN)
            assert VS_IDS.keys().isdisjoint(headers) and "copilot-integration-id" not in headers
        else:
            assert json.loads(upstream)["model"] == model
            assert headers["x-initiator"] == "agent"
            assert headers["editor-version"].startswith("agentgateway/")
        if case == "legacy":
            assert "editor-plugin-version" not in headers
        elif case == "messages" or (cancel and not inline):
            assert headers["editor-plugin-version"] == VS_VERSIONS["editor-plugin-version"]
            # The pinned Copilot provider sets its own API date for inference.
            assert headers["x-github-api-version"] == "2025-10-01"
            assert VS_IDS.keys().isdisjoint(headers)
            assert not any(value in header for value in VS_IDS.values() for header in headers.values())
        elif not inline:
            assert headers["editor-plugin-version"] == "copilot-chat/1.2.3"
        assert TEXT.encode() not in upstream and REVERSIBLE_TOKEN.encode() in upstream
        if case == "inline_error" or cancel:
            if case == "inline_error":
                assert status == 503 and json.loads(body)["error"]["code"] == "provider_error"
                assert b"private-provider-detail" not in body
            else:
                assert status is None and not body
            await check_accounting(admin, tmp_path / "gateway.log", destination, model, None, None, failure=case)
            return
        assert status == 200
        assert TEXT.encode() in body and REVERSIBLE_TOKEN.encode() not in body
        if case == "messages":
            assert json.loads(upstream)["tools"][0]["name"] == "lookup"
            events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: ")]
            arguments = "".join(e.get("delta", {}).get("partial_json", "") for e in events)
            assert restored.is_set() and json.loads(arguments) == {"person": TEXT}
            assert events[-1]["type"] == "message_stop"
        if case == "inline":
            for attempt in ({"path": "/chat/completions"}, {"path": endpoint + "?x=1"},
                            {"path": endpoint.replace("gpt", "%67pt")},
                            {"path": endpoint.replace(ENGINE, "other")}, {"origin": BUSINESS},
                            *({"origin": BUSINESS, "path": "/chat/completions",
                               "payload": {"model": name, "messages": [{"role": "user", "content": TEXT}]}}
                              for name in (ENGINE, "gpt-4o-copilot", "copilot-nes-oct", "copilot-nes-xtab",
                                           "copilot-nes-lysithea-24", "nes-callisto")),
                            {"credential": "token wrong"}, {"payload": inline_payload(TEXT) | {"model": model}},
                            {"payload": inline_payload(TEXT) | {"extra": {"context": [{"text": TEXT}]}}}):
                status, _ = await asyncio.to_thread(challenged_post, **attempt)
                assert status in (400, 403, 404) and len(calls) == 1
            grants.remove(f"model:{destination}:invoke")
            assert (await asyncio.to_thread(challenged_post))[0] == 403
            assert scans == [destination] and len(calls) == 1
            grants.append(f"model:{destination}:invoke")
            omit_model = True
            assert (await asyncio.to_thread(challenged_post))[0] == 403
            omit_model = False
            block = True
            assert (await asyncio.to_thread(challenged_post))[0] == 403
            assert scans == [destination] * 3 and len(calls) == 1
            block = False
            # Withhold the processor's successful scan reply until the client disconnects.
            # The one real completion must still be the only native row below.
            hold_scan = True
            assert await asyncio.to_thread(challenged_post) == (None, b"")
            hold_scan = False
            assert scans == [destination] * 4 and len(calls) == 1 and server_names == [host]
        if subscription:
            assert (await asyncio.to_thread(post, None, PROVIDER_TOKEN))[0] == (407 if challenge else 401)
            assert (await asyncio.to_thread(post, PROXY_KEY, None))[0] == 403

            async def rejected(expected, code, path=endpoint, payload=None):
                status, body = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN, path, payload)
                assert status == expected and json.loads(body)["error"]["code"] == code
                assert len(calls) == 1

            for denied in ("gemini-fixed", "remote/github/copilot/fixed"):
                payload = {"model": denied, "messages": [{"role": "user", "content": TEXT}]}
                await rejected(403, "permission_denied", "/chat/completions", payload)
            await rejected(400, "unknown_model", "/chat/completions", {**payload, "model": SUBSCRIPTION})
            grants.append("model:remote/github/copilot/fixed:invoke")
            for path, content in (("/responses", {"input": TEXT}),
                                  ("/v1/messages", {"messages": [{"role": "user", "content": TEXT}],
                                                    "stream": True, "max_tokens": 32})):
                denied = {"model": "gemini-fixed", **content}
                await rejected(400, "unsupported_feature", path, denied)
            grants.remove(f"model:{SUBSCRIPTION}:invoke")
            await rejected(403, "permission_denied")
            grants.append(f"model:{SUBSCRIPTION}:invoke")
            assert scans == [destination] and len(calls) == 1
            omit_model = True
            await rejected(403, "model_authorization_denied")
            assert scans == [destination] * 2
            omit_model = False
            if case == "subscription":
                # Exercise the gateway's own exclusion after a valid processor scan.
                substitute_model = "copilot-nes-lysithea-24"
                await rejected(403, "model_authorization_denied")
                assert scans == [destination] * 3
                substitute_model = None
            if challenge:
                block = True
                status, denial = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN)
                assert status == 403 and json.loads(denial)["error"]["code"] == "policy_blocked"
                assert scans == [destination] * 3 and len(calls) == 1
                block = False
        engine_online = False
        if inline:
            status, denial = await asyncio.to_thread(challenged_post)
        else:
            status, denial = await asyncio.to_thread(post, PROXY_KEY, PROVIDER_TOKEN)
        assert status == 503
        error = json.loads(denial)["error"]
        assert (error["code"], error["message"]) == ("processing_failed", "Copilot inspection failed")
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
                       for batch in exports for value in (TEXT, PROVIDER_TOKEN, PROXY_KEY, "test-key"))
        await check_accounting(admin, tmp_path / "gateway.log", destination, model,
                               "sse" if streaming else "http", tokens)
        if challenge and not inline:
            await asyncio.to_thread(check_inner_authority, client_tls, reads)
            await server.stop(0)

            def unavailable():
                with challenged_connection(client_tls, BUSINESS) as conn:
                    conn.request("GET", "/models", headers={"Authorization": PROVIDER_TOKEN, **SDK})
                    assert conn.getresponse().status >= 500 and not reads

            await asyncio.to_thread(unavailable)
