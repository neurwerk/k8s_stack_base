{{- define "infra-agentgateway.mcpUsage" -}}
{{- $dimensions := dict "server" "mcp.tool.target" "tool" "mcp.tool.name" -}}
{{- range $field := list "principal_id" "app_id" "credential_id" "credential_kind" "entry_mode" "policy_revision" -}}
{{- $_ := set $dimensions $field (printf "has(metadata.neurwerk_identity.%s) ? metadata.neurwerk_identity.%s : null" $field $field) -}}
{{- end -}}
{{- range $field := list "destination_kind" "destination_id" "provider_id" "binding_id" "protocol_profile" "operation_id" "provider_credential_source" "billing_classification" -}}
{{- $_ := set $dimensions $field (printf "has(metadata.neurwerk_admission.%s) ? metadata.neurwerk_admission.%s : null" $field $field) -}}
{{- end -}}
{{- $pairs := list -}}
{{- range $name, $expression := $dimensions -}}
{{- $pairs = append $pairs (printf "%s: (%s)" ($name | toJson) $expression) -}}
{{- end -}}
has(proxy.listener.name) && proxy.listener.name == "api-bindings"
  && has(mcp.methodName) && mcp.methodName == "tools/call"
  && has(mcp.tool.target) && has(mcp.tool.name)
  ? {"version": 1, "id": uuid(), "occurred_at": string(request.endTime),
     "dimensions": { {{ join ", " $pairs }} }}
  : null
{{- end -}}

{{/* Route authorization runs before extProc. Attribute only an otherwise
eligible exchange missing the grant for the matched, enabled server. */}}
{{- define "infra-agentgateway.mcpGrantDenial" -}}
{{- $routes := dict -}}
{{- $mcp := index .Values "mcp-servers" -}}
{{- if $mcp.enabled -}}
{{- range $server := include "infra-agentgateway.effectiveMcpServers" . | fromYamlArray -}}
{{- if or (not $server.contextforge) (has $server.name $mcp.contextforgeRoutesEnabled) -}}
{{- $clients := list "agentgateway" ($.Values.authKeycloak.studioClientId | default "studio") -}}
{{- range $.Values.aiGateway.approvedOidcClients -}}
{{- if has (printf "mcp-%s" $server.name) .bindings }}{{ $clients = append $clients .clientId }}{{ end -}}
{{- end -}}
{{- $name := include "infra-agentgateway.mcpResourceName" (dict "id" $server.name "component" "route") -}}
{{- $_ := set $routes $name (dict "server" $server.name "clients" $clients) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $routes -}}
has(proxy.error) && proxy.error.reason == "Authorization" && proxy.error.message == "authorization failed"
&& response.code == 403 && !has(proxy.upstreamDuration) && !has(metadata.neurwerk_admission)
&& has(proxy.listener.name) && proxy.listener.name == "api-bindings"
&& has(proxy.route.name) && proxy.route.namespace == "infra-agentgateway" && has(metadata.neurwerk_identity)
? {{ $routes | toJson }}.with(routes, proxy.route.name in routes ?
  routes[proxy.route.name].with(r, metadata.neurwerk_identity.with(i,
    i.contract_version == 1 && i.entry_mode == "api" && i.policy_revision == {{ include "infra-agentgateway.aiRevision" . | toJson }}
    && i.path == "/mcp/" + r.server && i.method in ["POST", "GET", "DELETE"]
    && i.provider_credential_source == "none" && size(i.provider_headers) == 0
    && "llm:invoke" in i.permissions && !(("mcp:" + r.server + ":invoke") in i.permissions)
    && i.request_id.matches("^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    && i.principal_id.matches("^[[:graph:]]{1,256}$")
    && (i.standard_oidc ? i.app_id in r.clients && i.credential_kind == null && i.credential_id == null :
        i.credential_kind in ["personal", "managed"] && i.credential_id.matches("^[[:graph:]]{1,256}$"))
    ? {"request_id": i.request_id, "principal_id": i.principal_id, "policy_revision": i.policy_revision,
       "decision": "permission_denied", "stage": "route_authorization", "entry_mode": "api", "transport": "http",
       "destination_kind": "mcp", "destination_id": r.server, "binding_id": "mcp-" + r.server,
       "protocol_profile": "mcp-streamable-http-v1", "operation_id": "exchange"}.merge(
         i.standard_oidc ? {} : {"credential_kind": i.credential_kind, "credential_id": i.credential_id})
    : null)) : null)
: null
{{- end -}}
{{- end -}}
