{{- define "infra-agentgateway.websocketEnabled" -}}
{{- range . }}{{ if .wsEntries }}true{{ break }}{{ end }}{{ end -}}
{{- end -}}

{{- define "infra-agentgateway.websocketPeer" -}}
has(source.subjectCn) && source.subjectCn == "monitor-agentgateway-extproc" &&
(!has(source.connectHeaders) || size(source.connectHeaders.raw()) == 0)
{{- end -}}

{{/* Select only native create operations and sources usable by at least one model.
Missing global credentials must not create even a private upstream route. */}}
{{- define "infra-agentgateway.websocketEntries" -}}
{{- $binding := .binding -}}
{{- $operation := dict -}}
{{- range $binding.operations -}}
{{- if and (get $.profiles .profile).websocket (eq .id "create") }}{{ $operation = . }}{{ end -}}
{{- end -}}
{{- if or $binding.local (not $operation) (ne $binding.credentialHeader "authorization") -}}
{{- fail "websocket requires a native external Responses profile" -}}
{{- end -}}
{{- $cfg := .root.Values.aiGateway -}}
{{- range $host := $binding.origins | default (list $binding.host) -}}
{{- if or (has $host (list $.root.Values.infraAgentgatewayWrapper.hostname $cfg.proxy.hostname $cfg.copilotProxy.hostname "infra-agentgateway-gateway" "monitor-agentgateway-extproc-service")) (hasSuffix ".svc" $host) (contains ".svc." $host) -}}
{{- fail "websocket upstream cannot be a gateway or internal service" -}}
{{- end -}}
{{- end -}}
{{- $entries := $binding.apiEntries -}}
{{- if or $binding.inspect $binding.copilot -}}
{{- $listener := ternary (replace "." "-" $binding.host) (printf "inspect-%s" $binding.id) ($binding.copilot | default false) -}}
{{- $entries = append $entries (dict "name" "proxy" "mode" "forward_proxy" "listener" $listener "source" "override") -}}
{{- end -}}
{{- $sources := list -}}
{{- range $binding.models -}}
{{- if and .profiles (not (has $operation.profile .profiles)) }}{{ continue }}{{ end -}}
{{- $sources = concat $sources .credentialSources -}}
{{- end -}}
{{- $routes := list -}}
{{- range $entry := $entries -}}
{{- if not (has $entry.source $sources) }}{{ continue }}{{ end -}}
{{- $path := first $operation.proxyPaths -}}
{{- if eq $entry.mode "api" }}{{ $path = printf "%s%s" $entry.prefix (first $operation.paths) }}{{ end -}}
{{- $routes = append $routes (merge (dict "path" $path "operation" $operation) $entry) -}}
{{- end -}}
{{- $routes | mustToJson -}}
{{- end -}}

{{- define "infra-agentgateway.websocketAuthorization" -}}
({{ include "infra-agentgateway.routeAuthorization" . }}) &&
(has(jwt.sub) || (has(extauthz.key_proof) && extauthz.key_proof.matches("^[0-9]{10}[.][0-9a-f]{64}$"))) &&
{{- if eq .entry.mode "forward_proxy" }}
!has(jwt.sub) && metadata.neurwerk_identity.provider_credential_source == "override" &&
{{- else }}
(!has(jwt.sub) || (has(jwt.exp) && (type(jwt.exp) == int || type(jwt.exp) == double))) &&
{{- end }}
{{- if .binding.copilot }}
size(metadata.neurwerk_identity.stripped_credential_headers) == 0 &&
{{- end }}
{{- if eq .entry.source "global" }}
!("authorization" in request.headers) &&
{{- else }}
"authorization" in request.headers &&
{{- end }}
request.headers.raw().all(h, size(request.headers.raw()[h]) == 1 &&
  {{- if .binding.copilot }}
  (h == "authorization" || size(request.headers[h]) <= 512) &&
  (h in {{ .allowed | toJson }} || {{ include "infra-agentgateway.clientMetadata" . }})
  {{- else }}
  h in {{ .allowed | toJson }}
  {{- end }})
{{- end -}}

{{- define "infra-agentgateway.websocketResponse" -}}
remove: [location, uri, set-cookie, authorization, x-neurwerk-ws-context, x-neurwerk-ws-check, x-neurwerk-ws-proof]
set:
  - {name: ':status', value: 'response.code >= 300 && response.code < 400 ? 502 : response.code'}
{{- end -}}
