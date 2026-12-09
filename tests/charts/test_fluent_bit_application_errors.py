"""Behavioral tests for Fluent Bit's application-error classifier."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CLASSIFIER = ROOT / "charts/fluent-bit/files/application-errors.lua"


class FluentBitApplicationErrorTests(unittest.TestCase):
    def test_only_dedicated_proxy_indexes_scanned_subscription_events(self) -> None:
        fixture = """
local uuid = "f572c809-2aa7-4be2-ab29-4a1f2234c88a"
local event = {version=1, id=uuid, occurred_at="2026-12-09T00:01:02.345678Z", http_status=200,
    outcome="success", cost_usd=0, request_text_inspection="scanned", headers="marker",
    dimensions={principal_id="verified-sub", binding_id="example", destination_id="copilot/nes", model="copilot/nes",
    provider_id="github-copilot", operation_id="create", destination_kind="model", entry_mode="forward_proxy",
    protocol_profile="github-copilot-chat-v1", provider_credential_source="override", billing_classification="subscription",
    prompt="marker"}}
local peer = {namespace_name="infra-agentgateway", pod_name="copilot-forward-proxy-12345-abcde", container_name="agentgateway"}
local function collect()
    local record = {application={scope="request", studio_copilot=event, kubernetes=peer}, kubernetes=peer,
                    log="raw marker", studio_copilot=event}
    local _,_,out = opensearch_record("kube", 123, record)
    return out
end
local out = collect()
assert(out.log == nil and out.studio_copilot.id == uuid)
assert(out.studio_copilot.headers == nil and out.studio_copilot.dimensions.prompt == nil)
assert(out.studio_copilot.cost_usd == 0 and out.studio_copilot.total_tokens == nil)
for key,wrong in pairs({namespace_name="other", pod_name="infra-agentgateway-gateway-abc-def", container_name="other"}) do
    local old = peer[key]; peer[key] = wrong
    assert(collect().studio_copilot == nil); peer[key] = old
end
for key,wrong in pairs({id="caller-id", version=2, outcome="ok", cost_usd=1, http_status=429,
                        occurred_at="marker", request_text_inspection="unknown"}) do
    local old = event[key]; event[key] = wrong
    assert(collect().studio_copilot == nil); event[key] = old
end
for key,wrong in pairs({model="wrong", principal_id="", binding_id="with spaces", entry_mode="api",
                        protocol_profile="unknown", provider_credential_source="global", billing_classification="metered"}) do
    local old = event.dimensions[key]; event.dimensions[key] = wrong
    assert(collect().studio_copilot == nil); event.dimensions[key] = old
end
event.http_status=429; event.outcome="failure"
assert(collect().studio_copilot.http_status == 429)
local _,_,spoof = opensearch_record("kube", 123, {studio_copilot=event, application={studio_copilot=event,kubernetes=peer}})
assert(spoof.studio_copilot == nil)
"""
        subprocess.run(["lua", "-"], input=f"dofile({json.dumps(str(CLASSIFIER))})\n" + fixture,
                       text=True, check=True, capture_output=True)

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
