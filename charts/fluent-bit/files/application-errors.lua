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

local copilot_profiles = {
    ["github-copilot-chat-v1"] = true, ["github-copilot-responses-v1"] = true,
    ["github-copilot-inline-v1"] = true,
}

local function identifier(value)
    return type(value) == "string" and #value <= 128 and value:match("^[%w][%w%._/%-]*$")
end

local function copilot_usage(event)
    if type(event) ~= "table" or type(event.dimensions) ~= "table" then return nil end
    local d = event.dimensions
    local status = event.http_status
    if event.version ~= 1 or event.cost_usd ~= 0 or event.request_text_inspection ~= "scanned"
        or type(event.id) ~= "string" or #event.id ~= 36
        or not event.id:match("^%x%x%x%x%x%x%x%x%-%x%x%x%x%-4%x%x%x%-[89abAB]%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$")
        or type(event.occurred_at) ~= "string" or #event.occurred_at > 30
        or not event.occurred_at:match("^%d%d%d%d%-%d%d%-%d%dT%d%d:%d%d:%d%d%.?%d*Z$")
        or type(status) ~= "number" or status ~= math.floor(status) or status < 100 or status > 599
        or not (event.outcome == "failure" or (event.outcome == "success" and status >= 200 and status < 300))
        or not identifier(d.principal_id) or not identifier(d.binding_id) or not identifier(d.destination_id)
        or d.model ~= d.destination_id or not copilot_profiles[d.protocol_profile]
        or d.provider_id ~= "github-copilot" or d.operation_id ~= "create" or d.destination_kind ~= "model"
        or d.entry_mode ~= "forward_proxy" or d.provider_credential_source ~= "override"
        or d.billing_classification ~= "subscription" then return nil end
    -- Construct both levels from reviewed fields; never index the supplied object.
    return {
        version = 1, id = event.id, occurred_at = event.occurred_at, http_status = status,
        outcome = event.outcome, cost_usd = 0, request_text_inspection = "scanned",
        dimensions = {
            principal_id = d.principal_id, binding_id = d.binding_id, destination_id = d.destination_id,
            model = d.model, provider_id = d.provider_id, operation_id = d.operation_id,
            destination_kind = d.destination_kind, protocol_profile = d.protocol_profile,
            entry_mode = d.entry_mode, provider_credential_source = d.provider_credential_source,
            billing_classification = d.billing_classification,
        },
    }
end

-- All applications share daily indices. Never dynamically map their JSON keys:
-- e.g. ts may be epoch seconds or an ISO timestamp, time may be a duration, and
-- error may be text or an object. Keep the complete original text searchable in
-- log; structured fields are used above for classification, not indexed as fields.
function opensearch_record(tag, timestamp, record)
    local result = {log = type(record.log) == "string" and record.log or ""}
    -- Only the gateway can supply this bounded, metadata-only usage envelope.
    -- Preserve its UUID across delivery retries; never index tool payloads.
    local application = record.application
    local kubernetes = record.kubernetes
    if type(kubernetes) == "table" and kubernetes.namespace_name == "infra-agentgateway"
        and kubernetes.container_name == "agentgateway" and type(kubernetes.pod_name) == "string"
        and kubernetes.pod_name:match("^copilot%-forward%-proxy%-%w+%-%w+$") then
        result.log = nil
        if type(application) == "table" and application.scope == "request" then
            result.studio_copilot = copilot_usage(application.studio_copilot)
        end
    end
    if type(kubernetes) == "table"
        and kubernetes.namespace_name == "infra-agentgateway"
        and type(kubernetes.pod_name) == "string"
        and string.match(kubernetes.pod_name, "^infra%-agentgateway%-gateway%-")
        and kubernetes.container_name == "agentgateway"
        and type(application) == "table"
        and type(application.studio_mcp) == "table" then
        local event = application.studio_mcp
        local dimensions = {}
        if type(event.dimensions) == "table" then
            for _, key in ipairs({"server", "tool", "principal_id", "app_id",
                "credential_id", "credential_kind", "entry_mode", "policy_revision",
                "destination_kind", "destination_id", "provider_id", "binding_id",
                "protocol_profile", "operation_id", "provider_credential_source",
                "billing_classification"}) do
                if type(event.dimensions[key]) == "string" then
                    dimensions[key] = event.dimensions[key]
                end
            end
        end
        result.studio_mcp = {
            version = event.version, id = event.id,
            occurred_at = event.occurred_at, dimensions = dimensions,
        }
    end
    if type(record.stream) == "string" then
        result.stream = record.stream
    end
    local metadata = record.kubernetes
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
        for _, key in ipairs({"level", "failure_type"}) do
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
