{{- define "infra-agentgateway.identityAttribute" -}}
has(metadata.neurwerk_identity) && has(metadata.neurwerk_identity.{{ . }}) ? metadata.neurwerk_identity.{{ . }} : has(metadata.neurwerk_admission) && has(metadata.neurwerk_admission.{{ . }}) ? metadata.neurwerk_admission.{{ . }} : null
{{- end -}}

{{/* v1.8 starts outbound processing before DNS/TLS. This is an attempt, not
proof of a provider write. Native storage persists error text independently
of field removals, so match the exact gateway-generated error as well. */}}
{{- define "infra-agentgateway.copilotDisconnect" -}}
{{- $targets := dict -}}
{{- $dynamic := dict -}}
{{- range $binding := include "infra-agentgateway.aiBindings" . | fromJsonArray -}}
{{- if not $binding.copilot }}{{ continue }}{{ end -}}
{{- if $binding.subscription }}{{ $dynamic = $binding }}{{ end -}}
{{- range $binding.models -}}
{{- $_ := set $targets .name (dict "binding" $binding.id "model" .upstreamModel "profiles" (.profiles | default $binding.profiles)) -}}
{{- end -}}
{{- end -}}
{{- if $targets -}}
backend.protocol == "llm" && has(proxy.requestProcessingDuration) && !has(proxy.upstreamDuration) &&
has(proxy.error) && proxy.error.reason == "DownstreamDisconnect" &&
proxy.error.message == "client disconnected before response" &&
extproc["neurwerk.request_context"].with(c,
  c.provider_id == "github-copilot" && c.entry_mode == "forward_proxy" &&
  c.principal_id == extauthz.principal_id && c.credential_id == extauthz.credential_id &&
  c.credential_kind == "personal" && c.credential_kind == extauthz.credential_kind &&
  c.provider_credential_source == "override" && c.target_credential_mode == "override" &&
  c.request_text_inspection == "scanned" && c.dispatch_binding_id == c.binding_id &&
  c.dispatch_destination_id == c.destination_id &&
  metadata.neurwerk_admission.all(k, c[k] == metadata.neurwerk_admission[k]) &&
  {{ $targets | toJson }}.with(targets, c.destination_id in targets &&
    targets[c.destination_id].with(t, c.binding_id == t.binding && c.protocol_profile in t.profiles &&
      ({{ if $dynamic }}c.destination_id == {{ $dynamic.subscription | toJson }} ?
        {{- include "infra-agentgateway.copilotSubscriptionModel" (dict "root" . "binding" $dynamic) | nindent 8 }} :
        {{ end }}c.requested_model == t.model && c.resolved_model == t.model))))
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.aiTelemetry" -}}
{{- $fields := dict -}}
{{- $ignored := `has(metadata.neurwerk_identity.stripped_credential_headers) ? metadata.neurwerk_identity.stripped_credential_headers : ["authorization", "authorization-neurwerk", "proxy-authorization", "x-neurwerk-authorization", "x-neurwerk-credential-mode", "x-api-key", "x-goog-api-key", "api-key"].filter(h, h in request.headers && (h in ["x-neurwerk-authorization", "x-neurwerk-credential-mode"] || size(request.headers.raw()[h]) != 1 || request.headers[h].contains(",")))` -}}
{{- $_ := set $fields "neurwerk.stripped_credential_headers" $ignored -}}
{{- $proxyIgnored := `has(source.connectHeaders) ? ["proxy-authorization", "x-neurwerk-authorization", "x-neurwerk-credential-mode", "authorization-neurwerk", "authorization"].filter(h, h in source.connectHeaders && (h != "proxy-authorization" || size(source.connectHeaders.raw()[h]) != 1 || source.connectHeaders[h].contains(","))) : []` -}}
{{- $_ := set $fields "neurwerk.ignored_proxy_credential_headers" $proxyIgnored -}}
{{- $_ := set $fields "neurwerk.credential_mode" `has(metadata.neurwerk_identity.provider_credential_source) ? metadata.neurwerk_identity.provider_credential_source : null` -}}
{{- $_ := set $fields "neurwerk.credential_strip_reason" (printf `size(%s) + size(%s) > 0 ? "warning: ignored credential headers" : null` $ignored $proxyIgnored) -}}
{{- range $field := list "destination_kind" "provider_id" "binding_id" "protocol_profile" "operation_id" "provider_credential_source" -}}
{{- $_ := set $fields (printf "neurwerk.%s" $field) (printf "has(metadata.neurwerk_admission) && has(metadata.neurwerk_admission.%s) ? metadata.neurwerk_admission.%s : null" $field $field) -}}
{{- end -}}
{{- range $field := list "request_id" "entry_mode" "policy_revision" "app_id" -}}
{{- $_ := set $fields (printf "neurwerk.%s" $field) (include "infra-agentgateway.identityAttribute" $field) -}}
{{- end -}}
{{- $_ := set $fields "neurwerk.matched_route" `has(proxy.route.name) ? proxy.route.name : null` -}}
{{- $_ := set $fields "neurwerk.transport" `has(metadata.neurwerk_admission) && has(metadata.neurwerk_transport) && metadata.neurwerk_transport in ["http", "sse"] ? metadata.neurwerk_transport : null` -}}
{{- range $field := list "destination_id" "requested_model" "resolved_model" "dispatch_binding_id" "dispatch_destination_id" -}}
{{- $_ := set $fields (printf "neurwerk.%s" $field) (printf `has(metadata.neurwerk_admission) && extproc != null && "neurwerk.request_context" in extproc && has(extproc["neurwerk.request_context"].%s) ? extproc["neurwerk.request_context"].%s : null` $field $field) -}}
{{- end -}}
{{/* default() cannot catch a field access on absent extProc metadata in native 1.6. */}}
{{- range $field := list "request_text_inspection" "target_credential_mode" "billing_classification" -}}
{{- $_ := set $fields (printf "neurwerk.%s" $field) (printf `has(metadata.neurwerk_admission) && extproc != null && "neurwerk.request_context" in extproc && has(extproc["neurwerk.request_context"].%s) ? extproc["neurwerk.request_context"].%s : "unknown"` $field $field) -}}
{{- end -}}
{{- $includedBindings := list -}}
{{- $localBindings := list -}}
{{- if .Values.aiGateway.enabled -}}
{{- range $binding := include "infra-agentgateway.aiBindings" . | fromJsonArray -}}
{{/* Copilot routes are validated as subscription-only. Codex requires explicit coverage. */}}
{{- if $binding.subscriptionBilling -}}
{{- $includedBindings = append $includedBindings $binding.id -}}
{{- else if $binding.local -}}
{{- $localBindings = append $localBindings $binding.id -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $localBindings -}}
{{- $existing := get $fields "neurwerk.billing_classification" -}}
{{- $_ := set $fields "neurwerk.billing_classification" (printf `has(metadata.neurwerk_admission) && extproc != null && "neurwerk.request_context" in extproc && has(extproc["neurwerk.request_context"].dispatch_binding_id) && extproc["neurwerk.request_context"].dispatch_binding_id in %s ? "self_hosted" : (%s)` ($localBindings | toJson) $existing) -}}
{{- end -}}
{{- if $includedBindings -}}
{{- $existing := get $fields "neurwerk.billing_classification" -}}
{{- $_ := set $fields "neurwerk.billing_classification" (printf `has(metadata.neurwerk_admission) && metadata.neurwerk_admission.provider_credential_source == "override" && extproc != null && "neurwerk.request_context" in extproc && has(extproc["neurwerk.request_context"].target_credential_mode) && extproc["neurwerk.request_context"].target_credential_mode == "override" && has(extproc["neurwerk.request_context"].dispatch_binding_id) && extproc["neurwerk.request_context"].dispatch_binding_id in %s ? "subscription" : (%s)` ($includedBindings | toJson) $existing) -}}
{{- end -}}
{{/* A selected target is not proof of an outbound attempt. Missing timing is unknown,
including immediate extProc rejections. HTTP 200 does not prove final stream success. */}}
{{- $attempt := "has(proxy.upstreamDuration)" -}}
{{- if .Values.aiGateway.enabled -}}
{{- with include "infra-agentgateway.copilotDisconnect" . -}}
{{- $attempt = printf "(%s || (%s))" $attempt . -}}
{{- end -}}
{{- end -}}
{{- $_ := set $fields "neurwerk.dispatch_attempted" (printf `has(metadata.neurwerk_admission) && %s ? true : null` $attempt) -}}
{{- $_ := set $fields "neurwerk.request_outcome" `!has(metadata.neurwerk_admission) ? "unknown" : has(proxy.error) ? "gateway_error" : default(response.code >= 400 && response.code <= 599, false) ? "http_error" : "unknown"` -}}
{{/* Known native reported accounting, independent of final delivery success.
Native 1.6.0 may default missing Chat/Gemini counters to zero: these flags do
not prove raw counter completeness or stream completion. A catalog cost alone
is insufficient because native pricing also coalesces absent usage to zero.
Historical/legacy requests keep absent flags. */}}
{{- $usageKnown := `has(llm.inputTokens) && has(llm.outputTokens) && has(llm.totalTokens)` -}}
{{- $_ := set $fields "neurwerk.token_usage_known" (printf `has(metadata.neurwerk_admission) ? (%s) : null` $usageKnown) -}}
{{- $_ := set $fields "neurwerk.cost_known" (printf `has(metadata.neurwerk_admission) ? (%s && has(llm.cost) && has(llm.costRates)) : null` $usageKnown) -}}
{{- $fields | toYaml -}}
{{- end -}}

{{- define "infra-agentgateway.modelUsageDatabase" -}}
llm: metadata
{{- if .root.Values.aiGateway.enabled }}
add:
  {{- include "infra-agentgateway.aiTelemetry" .root | nindent 2 }}
  {{/* The database inherits stdout removals. Restore attribution only for accounting. */}}
  agentgateway.user: {{ .user | quote }}
  agentgateway.group: 'coalesce(apiKey.group, jwt.groups[0], null)'
  neurwerk.credential_id: {{ include "infra-agentgateway.identityAttribute" "credential_id" | quote }}
  neurwerk.credential_kind: {{ include "infra-agentgateway.identityAttribute" "credential_kind" | quote }}
{{- end }}
{{- end -}}

{{- define "infra-agentgateway.databaseLogging" -}}
url: "postgresql://agentgateway:${AGENTGATEWAY_DATABASE_PASSWORD}@postgres-operations.infra-postgres-operations.svc.cluster.local:5432/agentgateway?sslmode=disable"
maxConnections: {{ . }}
{{- end -}}
