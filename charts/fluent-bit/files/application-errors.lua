-- Metric labels use fixed application/failure categories and Kubernetes container names.
local applications = {
    ["infra-agentgateway"] = "agentgateway",
    ["monitor-agentgateway-extproc"] = "agentgateway-extproc",
    ["monitor-pii-engine"] = "pii-engine",
    ["docling"] = "docling",
    ["auth-keycloak-api-key-bridge"] = "api-key-bridge",
    ["auth-keycloak"] = "keycloak",
    ["infra-postgres-auth"] = "postgres-auth",
    ["infra-postgres-operations"] = "postgres-operations",
}
for namespace, application in pairs(addon_applications or {}) do
    if applications[namespace] == nil then
        applications[namespace] = application
    end
end
local last_seen = {}

local function text(value)
    if type(value) ~= "string" then
        return ""
    end
    return value:sub(1, 4096):gsub("\27%[[%d;]*m", ""):lower()
end

local function contains(value, fragment)
    return value:find(fragment, 1, true) ~= nil
end

local function error_value(value)
    local value_text = text(value):match("^%s*(.-)%s*$")
    if value_text == "null" or value_text == "none" or value_text == '""' then
        return ""
    end
    return value_text
end

local levels = {
    trace = "TRACE", debug = "DEBUG", info = "INFO", information = "INFO",
    warn = "WARNING", warning = "WARNING", err = "ERROR", error = "ERROR",
    fatal = "FATAL", panic = "FATAL", critical = "FATAL",
}

local function log_level(record)
    for _, field in ipairs({"level", "levelname", "severity"}) do
        local value = text(record[field]):match("^%s*(%a+)%s*$")
        if levels[value] then
            return levels[value]
        end
    end
    local prefix = text(record.message or record.msg or record.log):gsub("^%s+", "")
    local native_level = prefix:match(
        "^%[%d%d%d%d/%d%d/%d%d %d%d:%d%d:%d%d%] +%[ *(%a+) *%] ")
    if levels[native_level] then
        return levels[native_level]
    end
    prefix = prefix:gsub("^%d%d%d%d%-%d%d%-%d%d[t ]%d%d:%d%d:%d%d[^%s]*%s+", "")
    prefix = prefix:gsub("^utc%s+", ""):gsub("^%[%d+%]%s*", "")
    local value = prefix:match("^%[(%a+)%]") or prefix:match("^(%a+)[%s:]")
    return levels[value] or "UNKNOWN"
end

local function classify(record, application)
    local message = text(record.message or record.msg or record.log)
    local level = log_level(record)
    local error_text = error_value(record.error)
    if type(record.error) == "table" then
        error_text = (error_value(record.error.type) .. " " .. error_value(record.error.code)
            .. " " .. error_value(record.error.message)):match("^%s*(.-)%s*$")
    end
    local diagnostic = message .. " " .. error_text
    local status_value = record["http.status"] or record.status_code or record.statusCode or record.status
    local status = nil
    if type(status_value) == "number" or type(status_value) == "string" then
        status = tonumber(status_value)
    end
    status = status or tonumber(message:match("http%.status=(%d%d%d)%f[%D]"))
        or tonumber(message:match('http/%d[%.%d]*"%s+(%d%d%d)%f[%D]'))
    local failure = level == "ERROR" or level == "FATAL"
    local warning = level == "WARNING"
    local transport_error = (" " .. message):match('%serror="([^"]*)"')
        or (" " .. message):match('%serror=([^%s,;]+)')
    local has_error = error_text ~= "" or error_value(transport_error) ~= ""

    -- DocumentDB deliberately rejects this Atlas-only capability probe with
    -- CommandNotFound so compatible clients can continue against a non-Atlas server.
    if application == "postgres-operations"
        and contains(diagnostic, "user request failed")
        and contains(diagnostic, "command 'atlasversion' not found")
        and contains(diagnostic, "error_code=59") then
        return nil
    end

    -- Only known caller outcomes are excluded. A 4xx alone may describe a
    -- dependency authentication failure rather than an expected caller denial.
    if contains(diagnostic, "request blocked by policy")
        or contains(diagnostic, "request blocked by data policy")
        or contains(diagnostic, "reason=engine_invalid_request")
        or contains(diagnostic, "reason=engine_request_too_large") then
        return nil
    end

    if contains(diagnostic, "client_aborted") or contains(diagnostic, "client disconnected")
        or contains(diagnostic, "client canceled") or contains(diagnostic, "client cancelled")
        or contains(diagnostic, "cancellederror") or contains(diagnostic, "aborterror") then
        return nil
    end
    if status == 408 or status == 504 then
        return "timeout"
    end
    if failure or warning or has_error then
        if contains(diagnostic, "timed out") or contains(diagnostic, "deadline exceeded")
            or contains(diagnostic, "deadline_exceeded") or contains(diagnostic, "timeout")
            or contains(diagnostic, "etimedout") then
            return "timeout"
        end
    end
    if status and status >= 500 and status < 600 then
        return "upstream_error"
    end
    if not (failure or warning or has_error) then
        return nil
    end
    if contains(diagnostic, "econnrefused") or contains(diagnostic, "econnreset")
        or contains(diagnostic, "connection refused") or contains(diagnostic, "connection reset")
        or contains(diagnostic, "failed to terminate tls") or contains(diagnostic, "tls handshake")
        or contains(diagnostic, "connecterror") or contains(diagnostic, "engine_unavailable") then
        return "connection_error"
    end
    if contains(diagnostic, "ext_proc processing failed closed") then
        return "processing_error"
    end
    if contains(diagnostic, "failed to process memory") then
        return "background_error"
    end
    if failure or has_error then
        if contains(diagnostic, "upload") or contains(diagnostic, "s3") then
            return "upload_error"
        end
        if contains(diagnostic, "conversion") or contains(diagnostic, "convert") then
            return "document_error"
        end
        if diagnostic:match("%f[%a]stream%f[%A]") or contains(diagnostic, "streaming") then
            return "stream_error"
        end
        return "application_error"
    end
    return nil
end

function application_error(tag, timestamp, record)
    -- Kubernetes metadata stays separate from application-supplied JSON fields.
    local payload = type(record.application) == "table" and record.application or record
    -- Reserved collector metadata is never accepted from application JSON.
    record.stack_log = {level = log_level(payload)}
    -- Never accept metric fields supplied in application JSON.
    record._stack_error_namespace = nil
    record._stack_error_application = nil
    record._stack_error_container = nil
    record._stack_error_kind = nil
    record._stack_error_timestamp = nil
    local metadata = record.kubernetes
    if type(metadata) ~= "table" then
        return 2, timestamp, record
    end
    local namespace = metadata.namespace_name
    if namespace == "infra-agentgateway" and metadata.container_name == "agentgateway"
        and text(metadata.pod_name):match("^copilot%-forward%-proxy%-")
        and payload.public_tunnel == true then
        local host = payload["tls.sni"]
        record.stack_log.tunnel_host = host
        record.stack_log.tunnel_result = log_level(payload) == "ERROR" and "failed" or "closed"
        record.stack_log.level = warn_unknown_tunnels and not reviewed_tunnels[host] and "WARNING" or "INFO"
        return 2, timestamp, record
    end
    local application = applications[namespace]
    if namespace == "infra-rook-ceph" and text(metadata.pod_name):match("^rook%-ceph%-rgw%-") then
        application = "object-storage"
    elseif namespace == "kube-system" and metadata.container_name == "traefik" then
        application = "traefik"
    end
    if not application then
        return 2, timestamp, record
    end
    local kind = classify(payload, application)
    if not kind then
        return 2, timestamp, record
    end
    local seconds = type(timestamp) == "table" and timestamp.sec or timestamp
    if type(seconds) ~= "number" or seconds <= 0 or seconds > os.time() + 60 then
        return 2, timestamp, record
    end
    local container = type(metadata.container_name) == "string" and metadata.container_name or ""
    local key = namespace .. ":" .. application .. ":" .. container .. ":" .. kind
    last_seen[key] = math.max(last_seen[key] or 0, seconds)
    record._stack_error_namespace = namespace
    record._stack_error_application = application
    record._stack_error_container = container
    record._stack_error_kind = kind
    record.stack_log.failure_type = kind
    record._stack_error_timestamp = last_seen[key]
    return 2, timestamp, record
end

local usage_dimensions = {
    "principal_id", "app_id", "credential_id", "credential_kind", "entry_mode",
    "policy_revision", "destination_kind", "destination_id", "provider_id", "binding_id",
    "protocol_profile", "operation_id", "provider_credential_source", "billing_classification",
}

-- Preserve the producer's UUID across retries. Only project named string dimensions.
local function usage_envelope(event, extra_dimensions)
    local dimensions = {}
    if type(event.dimensions) == "table" then
        for _, fields in ipairs({usage_dimensions, extra_dimensions}) do
            for _, key in ipairs(fields) do
                if type(event.dimensions[key]) == "string" then
                    dimensions[key] = event.dimensions[key]
                end
            end
        end
    end
    return {
        version = event.version, id = event.id,
        occurred_at = event.occurred_at, dimensions = dimensions,
    }
end

local hex4 = string.rep("[0-9a-f]", 4)
local gateway_uuid = "^" .. hex4:rep(2) .. ("%-" .. hex4):rep(3) .. "%-" .. hex4:rep(3) .. "$"

local function mcp_server_id(value)
    if #value > 48 then return false end
    for label in (value .. "."):gmatch("(.-)%.") do
        if not label:match("^[a-z0-9][a-z0-9-]*$") or label:sub(-1) == "-" then
            return false
        end
    end
    return true
end

-- Admission denials are not usage. Preserve only bounded identity and route facts.
local function grant_denial(event, stage)
    if type(event) ~= "table" or event.decision ~= "permission_denied"
        or event.stage ~= stage
        or (event.entry_mode ~= "api" and event.entry_mode ~= "forward_proxy")
        or (event.transport ~= "http" and event.transport ~= "websocket")
        or (event.destination_kind ~= "model" and event.destination_kind ~= "mcp")
        or (event.credential_id == nil) ~= (event.credential_kind == nil)
        or (event.credential_kind ~= nil and event.credential_kind ~= "managed"
            and event.credential_kind ~= "personal") then
        return nil
    end
    local result = {}
    for _, key in ipairs({"principal_id", "credential_id", "credential_kind", "request_id",
        "entry_mode", "provider_id", "binding_id", "destination_kind", "destination_id",
        "protocol_profile", "operation_id", "policy_revision", "transport", "decision", "stage"}) do
        local value = event[key]
        if value ~= nil or (key ~= "credential_id" and key ~= "credential_kind" and key ~= "provider_id") then
            if type(value) ~= "string" or #value == 0 or #value > 256 or value:find("%c")
                or value:find("^%s") or value:find("%s$") then
                return nil
            end
            result[key] = value
        end
    end
    if stage == "route_authorization" and (
        event.entry_mode ~= "api" or event.transport ~= "http" or event.destination_kind ~= "mcp"
        or event.provider_id ~= nil or event.binding_id ~= "mcp-" .. event.destination_id
        or event.operation_id ~= "exchange" or event.protocol_profile ~= "mcp-streamable-http-v1"
        or not mcp_server_id(event.destination_id) or not event.request_id:match(gateway_uuid)
        or #event.policy_revision ~= 64
        or not event.policy_revision:match("^[0-9a-f]+$")) then
        return nil
    end
    return result
end

local websocket_outcomes = {
    provider_outcome = {completed = true, incomplete = true, failed = true, unknown = true},
    validation = {accepted = true, rejected = true, unknown = true},
    delivery = {written = true, partial = true, withheld = true, unknown = true},
    usage_evidence = {validated = true, unavailable = true},
}

local function nonnegative_integer(value)
    return type(value) == "number" and value >= 0 and value < 2 ^ 53 and value % 1 == 0
end

local function websocket_usage(event)
    if type(event) ~= "table" or event.version ~= 1
        or type(event.id) ~= "string" or type(event.occurred_at) ~= "string"
        or type(event.dimensions) ~= "table" or event.dimensions.transport ~= "websocket"
        or not nonnegative_integer(event.duration_ms) then
        return nil
    end
    local usage = usage_envelope(event, {"requested_model", "resolved_model", "model", "transport"})
    for key, allowed in pairs(websocket_outcomes) do
        if not allowed[event[key]] then
            return nil
        end
        usage[key] = event[key]
    end
    usage.duration_ms = event.duration_ms
    for _, key in ipairs({"input_tokens", "output_tokens", "total_tokens",
        "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"}) do
        if nonnegative_integer(event[key]) then
            usage[key] = event[key]
        end
    end
    return usage
end

-- All applications share daily indices. Never dynamically map their JSON keys:
-- e.g. ts may be epoch seconds or an ISO timestamp, time may be a duration, and
-- error may be text or an object. Keep ordinary application text searchable in log.
function opensearch_record(tag, timestamp, record)
    local result = {log = type(record.log) == "string" and record.log or ""}
    local application = record.application
    local metadata = record.kubernetes
    -- If Kubernetes enrichment failed, even the parsed application can be absent.
    -- Recognize the producer's JSON prefix only for redaction, never for projection.
    local event = type(application) == "table" and application.event
    for _, kind in ipairs({"websocket_operation", "grant_denial"}) do
        if event == kind or result.log:match('^%s*{%s*"event"%s*:%s*"' .. kind .. '"') then
            result.log = kind
            break
        end
    end
    -- Gateway access logs start with level/time/scope. The audit key can be late
    -- in the raw line, including when parsing or Kubernetes enrichment failed.
    local route_denial = type(application) == "table" and application.mcp_grant_denial ~= nil
    if route_denial or result.log:find('"mcp_grant_denial"%s*:') then
        result.log = "grant_denial"
    end
    if type(metadata) == "table" and type(metadata.pod_name) == "string"
        and type(application) == "table" then
        if metadata.namespace_name == "infra-agentgateway"
            and metadata.pod_name:match("^infra%-agentgateway%-gateway%-")
            and metadata.container_name == "agentgateway" then
            if route_denial and application.studio_mcp == nil and application.studio_websocket == nil
                and application.grant_denial == nil and event == nil then
                result.grant_denial = grant_denial(application.mcp_grant_denial, "route_authorization")
            elseif result.log ~= "grant_denial" and type(application.studio_mcp) == "table" then
                result.studio_mcp = usage_envelope(application.studio_mcp, {"server", "tool"})
            end
        elseif metadata.namespace_name == "monitor-agentgateway-extproc"
            and metadata.pod_name:match("^monitor%-agentgateway%-extproc%-deployment%-")
            and metadata.container_name == "extproc" and not route_denial then
            if event == "websocket_operation" then
                result.studio_websocket = websocket_usage(application.studio_websocket)
            elseif event == "grant_denial" then
                result.grant_denial = grant_denial(application.grant_denial, "request_admission")
            end
        end
    end
    if type(record.stream) == "string" then
        result.stream = record.stream
    end
    if type(metadata) == "table" then
        local safe = {}
        for _, key in ipairs({"namespace_name", "pod_name", "container_name",
            "pod_id", "pod_ip", "host", "docker_id", "container_image", "container_hash"}) do
            if type(metadata[key]) == "string" then
                safe[key] = metadata[key]
            end
        end
        if next(safe) ~= nil then
            result.kubernetes = safe
        end
    end
    if type(record.stack_log) == "table" then
        local safe = {}
        for _, key in ipairs({"level", "failure_type", "tunnel_host", "tunnel_result"}) do
            if type(record.stack_log[key]) == "string" then
                safe[key] = record.stack_log[key]
            end
        end
        if next(safe) ~= nil then
            result.stack_log = safe
        end
    end
    return 2, timestamp, result
end
