"""Behavioral tests for Fluent Bit's application-error classifier."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CLASSIFIER = ROOT / "charts/fluent-bit/files/application-errors.lua"


class FluentBitApplicationErrorTests(unittest.TestCase):
    def test_only_gateway_usage_metadata_survives_ingestion(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local event = {{
    version = 1, id = "f572c809-2aa7-4be2-ab29-4a1f2234c88a",
    occurred_at = "2026-11-19T14:00:00Z",
    dimensions = {{server = "search", tool = "lookup", principal_id = "person",
                   app_id = "studio", arguments = {{query = "must not be indexed"}}}},
    arguments = {{query = "must not be indexed"}},
}}
for _, case in ipairs({{
    {{"infra-agentgateway", "infra-agentgateway-gateway-one", "agentgateway", true}},
    {{"other", "infra-agentgateway-gateway-one", "agentgateway", false}},
    {{"infra-agentgateway", "contextforge-providers-one", "agentgateway", false}},
    {{"infra-agentgateway", "infra-agentgateway-gateway-one", "sidecar", false}},
}}) do
    local record = {{
        log = "original text",
        application = {{studio_mcp = event, unrelated = {{secret = "not indexed"}},
                       kubernetes = {{namespace_name = "infra-agentgateway"}}}},
        kubernetes = {{namespace_name = case[1], pod_name = case[2], container_name = case[3]}},
    }}
    local _, _, output = opensearch_record("kube.fixture", 123, record)
    assert((output.studio_mcp ~= nil) == case[4])
    assert(output.application == nil and output.unrelated == nil)
    if case[4] then
        assert(output.studio_mcp.id == event.id)
        assert(output.studio_mcp.occurred_at == event.occurred_at)
        assert(output.studio_mcp.dimensions.server == "search")
        assert(output.studio_mcp.dimensions.principal_id == "person")
        assert(output.studio_mcp.arguments == nil)
        assert(output.studio_mcp.dimensions.arguments == nil)
    end
end
local _, _, missing = opensearch_record("kube.fixture", 123, {{application = {{studio_mcp = event}}}})
assert(missing.studio_mcp == nil)
"""
        subprocess.run(["lua", "-"], input=fixture, text=True, check=True, capture_output=True)

    def test_only_extproc_websocket_operations_supply_bounded_usage(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local namespace = "monitor-agentgateway-extproc"
local pod = namespace .. "-deployment-6c8b78f895-abcde"
local event = {{
    version = 1, id = "46b2bbcb-aa46-4e02-bc78-6eb50c340450",
    occurred_at = "2026-12-19T14:00:00.123Z",
    dimensions = {{
        principal_id = "person", credential_id = "key-id", operation_id = "create",
        transport = "websocket", requested_model = "alias", resolved_model = "upstream", model = "catalog",
        request_id = "private", conversation_id = "private", tool = "unexpected", app_id = {{nested = true}},
    }},
    provider_outcome = "completed", validation = "accepted", delivery = "written",
    usage_evidence = "validated", duration_ms = 25, input_tokens = 8, output_tokens = 2,
    total_tokens = 10, cache_read_tokens = 0, cache_write_tokens = 1, reasoning_tokens = 1,
    response = {{content = "private"}},
}}
local function project(ns, name, container, kind)
    local record = {{
        log = "unprojected private dimensions",
        kubernetes = {{namespace_name = ns, pod_name = name, container_name = container}},
        application = {{
            event = kind, studio_websocket = event, studio_mcp = event,
            kubernetes = {{namespace_name = namespace, pod_name = pod, container_name = "extproc"}},
        }},
    }}
    application_error("kube.fixture", 123, record)
    local _, _, output = opensearch_record("kube.fixture", 123, record)
    assert(output.application == nil and output.studio_mcp == nil)
    if kind == "websocket_operation" then assert(output.log == kind) end
    return output.studio_websocket
end
local kind = "websocket_operation"
local raw = '{{"event":"websocket_operation","studio_websocket":{{"principal_id":"person"}}}}'
for _, record in ipairs({{
    {{log = raw}},
    {{log = raw, application = {{event = kind, studio_websocket = event}}}},
}}) do
    application_error("kube.fixture", 123, record)
    local _, _, output = opensearch_record("kube.fixture", 123, record)
    assert(output.log == kind and output.studio_websocket == nil)
end
assert(project(namespace, nil, "extproc", kind) == nil)
assert(project("other", pod, "extproc", kind) == nil)
assert(project(namespace, namespace .. "-other-abcde", "extproc", kind) == nil)
assert(project(namespace, pod, "sidecar", kind) == nil)
assert(project(namespace, pod, "extproc", kind .. "_debug") == nil)
local usage = project(namespace, pod, "extproc", kind)
assert(usage.id == event.id and usage.occurred_at == event.occurred_at and usage.version == 1)
assert(usage.provider_outcome == "completed" and usage.validation == "accepted" and usage.delivery == "written")
assert(usage.usage_evidence == "validated" and usage.duration_ms == 25 and usage.response == nil)
assert(usage.input_tokens == 8 and usage.output_tokens == 2 and usage.total_tokens == 10)
assert(usage.cache_read_tokens == 0 and usage.cache_write_tokens == 1 and usage.reasoning_tokens == 1)
local dims = usage.dimensions
assert(dims.principal_id == "person" and dims.credential_id == "key-id" and dims.transport == "websocket")
assert(dims.model == "catalog" and dims.requested_model == "alias" and dims.resolved_model == "upstream")
assert(dims.operation_id == "create" and dims.request_id == nil and dims.conversation_id == nil)
assert(dims.app_id == nil and dims.tool == nil)
event.input_tokens, event.output_tokens, event.total_tokens = -1, 0.5, {{nested = true}}
usage = project(namespace, pod, "extproc", kind)
assert(usage.input_tokens == nil and usage.output_tokens == nil and usage.total_tokens == nil)
"""
        subprocess.run(["lua", "-"], input=fixture, text=True, check=True, capture_output=True)

    def test_mcp_route_denial_is_redacted_before_trusting_the_gateway(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local ns, pod = "infra-agentgateway", "infra-agentgateway-gateway-abc-123"
local gateway = {{namespace_name = ns, pod_name = pod, container_name = "agentgateway"}}
local audit = {{
    request_id = "018ce61a-45ba-7e53-8e10-f735f327d859", principal_id = "person",
    credential_kind = "managed", credential_id = "key-id", policy_revision = string.rep("a", 64),
    binding_id = "mcp-search", entry_mode = "api", transport = "http", destination_kind = "mcp",
    destination_id = "search", protocol_profile = "mcp-streamable-http-v1", operation_id = "exchange",
    decision = "permission_denied", stage = "route_authorization",
    permissions = {{"private"}}, arguments = "not indexed",
}}
local raw = '{{"level":"info","time":"now","scope":"request","pad":"' .. string.rep("x", 4200)
    .. '","mcp_grant_denial":{{"principal_id":"person"}}}}'
local function project(meta, body)
    local record = {{log = raw, application = body, kubernetes = meta}}
    application_error("kube.fixture", 123, record)
    local _, _, output = opensearch_record("kube.fixture", 123, record)
    assert(output.log == "grant_denial" and output.application == nil)
    assert(output.studio_websocket == nil and output.studio_mcp == nil)
    return output.grant_denial
end
local event = {{mcp_grant_denial = audit, kubernetes = gateway}}
assert(project(nil, nil) == nil and project(nil, event) == nil and project(gateway, nil) == nil)
for _, bad in ipairs({{
    {{"other", pod, "agentgateway"}}, {{ns, "copilot-forward-proxy-abc", "agentgateway"}}, {{ns, pod, "other"}},
}}) do
    assert(project({{namespace_name=bad[1], pod_name=bad[2], container_name=bad[3]}}, event) == nil)
end
assert(project(gateway, {{mcp_grant_denial = "bad"}}) == nil)
for _, field in ipairs({{"grant_denial", "studio_mcp", "studio_websocket"}}) do
    assert(project(gateway, {{mcp_grant_denial = audit, [field] = {{}}}}) == nil)
end
local result = project(gateway, event)
assert(result.principal_id == "person" and result.credential_id == "key-id")
assert(result.stage == "route_authorization" and result.destination_id == "search")
assert(result.permissions == nil and result.arguments == nil)
for k, bad in pairs({{stage="request_admission", destination_kind="model", binding_id="mcp-other",
    protocol_profile="other", operation_id="call", entry_mode="forward_proxy", transport="websocket",
    provider_id="external", credential_id="", policy_revision="bad", principal_id=" ", request_id={{}}}}) do
    local old = audit[k]
    audit[k] = bad
    assert(project(gateway, event) == nil)
    audit[k] = old
end
audit.credential_id = nil
assert(project(gateway, event) == nil)
audit.credential_kind = nil
assert(project(gateway, event).principal_id == "person")
for _, id in ipairs({{"tools.example", "a.b-1.z", string.rep("a", 48)}}) do
    audit.destination_id, audit.binding_id = id, "mcp-" .. id
    assert(project(gateway, event).destination_id == id)
end
for _, id in ipairs({{"", ".a", "a.", "a..b", "-a", "a-", "a.-b", "a-.b", "A", "a_b", "a/b", string.rep("a", 49)}}) do
    audit.destination_id, audit.binding_id = id, "mcp-" .. id
    assert(project(gateway, event) == nil)
end
audit.destination_id, audit.binding_id = "search", "mcp-search"
for _, id in ipairs({{"018ce61z-45ba-7e53-8e10-f735f327d859", "018ce61-a45ba-7e53-8e10-f735f327d859"}}) do
    audit.request_id = id
    assert(project(gateway, event) == nil)
end
"""
        subprocess.run(["lua", "-"], input=fixture, text=True, check=True, capture_output=True)

    def test_grant_denials_keep_only_trusted_attribution_without_usage(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local ns = "monitor-agentgateway-extproc"
local pod = ns .. "-deployment-abc-123"
local trusted = {{namespace_name = ns, pod_name = pod, container_name = "extproc"}}
local audit = {{
    request_id = "request-1", principal_id = "person", credential_id = "key-id",
    credential_kind = "personal", binding_id = "copilot", entry_mode = "forward_proxy",
    destination_kind = "model", destination_id = "remote/github/copilot/subscription",
    provider_id = "github-copilot", protocol_profile = "github-copilot-responses-v1",
    operation_id = "create", policy_revision = "revision", transport = "http",
    decision = "permission_denied", stage = "request_admission",
}}
local raw = '{{"event":"grant_denial","grant_denial":{{"principal_id":"person"}}}}'
local function project(meta, body)
    local record = {{log = raw, application = body, kubernetes = meta}}
    application_error("kube.fixture", 123, record)
    local _, _, output = opensearch_record("kube.fixture", 123, record)
    assert(output.log == "grant_denial" and output.application == nil)
    assert(output.studio_websocket == nil and output.studio_mcp == nil)
    return output.grant_denial
end
local event = {{event = "grant_denial", grant_denial = audit, kubernetes = trusted}}
assert(project(nil, nil) == nil and project(nil, event) == nil)
assert(project(trusted, nil) == nil)
for _, bad in ipairs({{
    {{"other", pod, "extproc"}}, {{ns, "other", "extproc"}}, {{ns, pod, "other"}},
}}) do
    assert(project({{namespace_name=bad[1], pod_name=bad[2], container_name=bad[3]}}, event) == nil)
end
assert(project(trusted, {{grant_denial = audit}}) == nil)
audit.permissions, audit.payload, audit.input_tokens = {{"private"}}, "private", 15
for _, transport in ipairs({{"http", "websocket"}}) do
    audit.transport = transport
    local projected = project(trusted, event)
    assert(projected.permissions == nil and projected.payload == nil and projected.input_tokens == nil)
    for k, v in pairs(audit) do
        if k ~= "permissions" and k ~= "payload" and k ~= "input_tokens" then assert(projected[k] == v) end
    end
end
for k, value in pairs({{request_id = {{}}, principal_id = "", decision = "allow", stage = "usage",
                       credential_id = string.rep("a", 257), transport = "other"}}) do
    local original = audit[k]
    audit[k] = value
    assert(project(trusted, event) == nil)
    audit[k] = original
end
audit.credential_id = nil
assert(project(trusted, event) == nil)
audit.credential_kind = nil
assert(project(trusted, event).principal_id == "person")
"""
        subprocess.run(["lua", "-"], input=fixture, text=True, check=True, capture_output=True)

    def test_empty_error_fields_do_not_classify_success_or_hide_failure(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local timestamp = {{sec = os.time(), nsec = 123}}
for _, case in ipairs({{
    {{{{level = "debug", message = "request completed error=null, duration=1ms"}}, false}},
    {{{{level = "debug", message = 'request completed error="", duration=1ms'}}, false}},
    {{{{level = "debug", message = "request completed", error = "null"}}, false}},
    {{{{level = "debug", message = "request completed", error = {{}}}}, false}},
    {{{{level = "error", message = "request failed error=null, duration=1ms"}}, "application_error"}},
    {{{{level = "error", message = "connection refused", error = ""}}, "connection_error"}},
    {{{{level = "debug", message = 'request error="connection refused", duration=1ms'}}, "connection_error"}},
}}) do
    local record = {{
        log = "original record",
        application = case[1],
        kubernetes = {{namespace_name = "infra-agentgateway", container_name = "agentgateway"}},
    }}
    local code, output_time, output = application_error("kube.test", timestamp, record)
    assert((output._stack_error_kind or false) == case[2], case[1].message)
    assert(code == 2 and output_time == timestamp and output.log == "original record")
    assert(output.stack_log.level == string.upper(case[1].level))
end
"""
        subprocess.run(
            ["lua", "-"], input=fixture, text=True, check=True, capture_output=True
        )

    def test_dependency_403_is_preserved_and_known_caller_denial_is_not_an_error(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
for _, case in ipairs({{
    {{{{level = "error", message = "MCP dependency authentication rejected", status_code = 403}}, "application_error"}},
    {{{{level = "error", message = "upstream request rejected http.status=403 error=forbidden"}}, "application_error"}},
    {{{{level = "error", message = "request blocked by policy", status_code = 403}}, false}},
    {{{{level = "info", message = '"GET /private HTTP/1.1" 403'}}, false}},
}}) do
    local record = {{
        application = case[1],
        kubernetes = {{namespace_name = "infra-agentgateway", container_name = "agentgateway"}},
    }}
    application_error("kube.test", os.time(), record)
    assert((record._stack_error_kind or false) == case[2], case[1].message)
    assert(record.stack_log.level == string.upper(case[1].level))
end
"""
        subprocess.run(
            ["lua", "-"], input=fixture, text=True, check=True, capture_output=True
        )

    def test_native_severity_and_existing_application_prefixes(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local timestamp = {{sec = os.time(), nsec = 123}}
for _, case in ipairs({{
    {{"[2026/01/02 03:04:05] [ warn] [engine] retry scheduled", "WARNING"}},
    {{"[2026/01/02 03:04:05] [error] [output] delivery failed", "ERROR"}},
    {{"[2026/01/02 03:04:05] [ info] [engine] started", "INFO"}},
    {{"[2026/01/02 03:04:05] [debug] [engine] processing", "DEBUG"}},
    {{"[2026/01/02 03:04:05] [trace] [engine] processing", "TRACE"}},
    {{"[2026/01/02 03:04] [error] malformed timestamp", "UNKNOWN"}},
    {{"response: [2026/01/02 03:04:05] [error] embedded prefix", "UNKNOWN"}},
    {{"[response] error detail", "UNKNOWN"}},
    {{"[2026/01/02 03:04:05] [errors] not a severity", "UNKNOWN"}},
    {{"[2026/01/02 03:04:05] [error]suffix not a severity field", "UNKNOWN"}},
    {{"2026-01-02T03:04:05.123Z ERROR application failed", "ERROR"}},
    {{"2026-01-02 03:04:05 UTC [42] WARNING application retry", "WARNING"}},
    {{"[ERROR] application failed", "ERROR"}},
    {{"INFO: application started", "INFO"}},
}}) do
    local record = {{log = case[1]}}
    local code, output_time, output = application_error("kube.test", timestamp, record)
    assert(output.stack_log.level == case[2], case[1] .. ": " .. output.stack_log.level)
    assert(code == 2 and output_time == timestamp and output.log == case[1])
end
for _, field in ipairs({{"level", "levelname", "severity"}}) do
    local record = {{message = "[2026/01/02 03:04:05] [error] [engine] failed"}}
    record[field] = "info"
    application_error("kube.test", timestamp, record)
    assert(record.stack_log.level == "INFO")
end
"""
        subprocess.run(
            ["lua", "-"], input=fixture, text=True, check=True, capture_output=True
        )

    def test_mixed_json_types_do_not_escape_into_shared_index(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})
local timestamp = {{sec = os.time(), nsec = 123}}
for _, payload in ipairs({{
    {{ts = 123.5, time = "2026-01-01T00:00:00Z", error = "connection refused"}},
    {{ts = "2026-01-01T00:00:00Z", time = "12ms", error = {{message = "connection refused"}}}},
}}) do
    payload.level = "error"
    payload.kubernetes = {{namespace_name = "untrusted"}}
    payload.stack_log = {{level = "INFO"}}
    local record = {{
        log = '{{"original":"retained for search"}}',
        stream = "stderr",
        application = payload,
        kubernetes = {{namespace_name = "infra-postgres-auth", pod_name = "test-pod"}},
    }}
    application_error("kube.test", timestamp, record)
    assert(record._stack_error_kind == "connection_error")
    assert(record._stack_error_namespace == "infra-postgres-auth")
    local code, output_time, output = opensearch_record("kube.test", timestamp, record)
    assert(code == 2 and output_time == timestamp)
    assert(output.log == record.log and output.stream == "stderr")
    assert(output.kubernetes.namespace_name == "infra-postgres-auth")
    assert(output.kubernetes.pod_name == "test-pod")
    assert(output.stack_log.level == "ERROR")
    assert(output.stack_log.failure_type == "connection_error")
    assert(output.application == nil and output.ts == nil and output.time == nil)
    assert(output._stack_error_kind == nil)
end
local plain = {{log = "unstructured log", kubernetes = "invalid", stream = {{}}}}
application_error("kube.test", timestamp, plain)
local _, _, output = opensearch_record("kube.test", timestamp, plain)
assert(output.log == "unstructured log")
assert(output.kubernetes == nil and output.stream == nil)
assert(output.stack_log.level == "UNKNOWN")
"""
        subprocess.run(
            ["lua", "-"], input=fixture, text=True, check=True, capture_output=True
        )

    def test_expected_documentdb_probe_is_the_only_scoped_exclusion(self) -> None:
        fixture = f"""
dofile({json.dumps(str(CLASSIFIER))})

local function classified(namespace, message)
    local record = {{
        log = message,
        kubernetes = {{ namespace_name = namespace }},
    }}
    application_error("kube.test", os.time(), record)
    return record._stack_error_kind
end

local atlas_probe = "ERROR gateway.request: User request failed. "
    .. "error_message_internal=Command 'atlasVersion' not found. error_code=59"

assert(classified("infra-postgres-operations", atlas_probe) == nil)
assert(classified(
    "infra-postgres-operations",
    "ERROR gateway.request: User request failed. "
        .. "error_message_internal=Command 'otherCommand' not found. error_code=59"
) == "application_error")
assert(classified("infra-postgres-auth", atlas_probe) == "application_error")
assert(classified(
    "infra-postgres-operations",
    "ERROR gateway runtime connection reset"
) == "connection_error")
"""

        subprocess.run(
            ["lua", "-"],
            input=fixture,
            text=True,
            check=True,
            capture_output=True,
        )


if __name__ == "__main__":
    unittest.main()
