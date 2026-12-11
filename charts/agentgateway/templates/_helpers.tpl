{{- define "infra-agentgateway.modelResourceName" -}}
{{- $normalized := regexReplaceAll "[^a-z0-9.-]" (. | lower) "-" -}}
{{- if le (len $normalized) 50 -}}
{{- $normalized -}}
{{- else -}}
{{- printf "%s-%s" (trunc 41 $normalized | trimSuffix "-" | trimSuffix ".") (sha256sum $normalized | trunc 8) -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.mcpResourceName" -}}
{{- printf "mcp-%s-%s" .id .component -}}
{{- end -}}

{{- define "infra-agentgateway.piiMode" -}}
{{- if hasKey . "piiMode" -}}
{{- if hasKey . "piiEnabled" }}{{ fail "select only one of piiMode and legacy piiEnabled" }}{{ end -}}
{{- if not (has .piiMode (list "enforce" "observe" "disabled")) }}{{ fail "piiMode must be enforce, observe or disabled" }}{{ end -}}
{{- .piiMode -}}
{{- else if hasKey . "piiEnabled" -}}
{{- if not (kindIs "bool" .piiEnabled) }}{{ fail "piiEnabled must be a boolean" }}{{ end -}}
{{- ternary "enforce" "disabled" .piiEnabled -}}
{{- else -}}enforce{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.effectiveModels" -}}
{{- $catalog := .Values.openrouterCatalog.models | default list -}}
{{- $exclusions := .Values.openrouterCatalog.excludedModels | default list -}}
{{- if ne (len $exclusions) (len ($exclusions | uniq)) -}}
{{- fail "openrouterCatalog.excludedModels must not contain duplicates" -}}
{{- end -}}
{{- $catalogUpstreams := dict -}}
{{- $catalogNames := dict -}}
{{- range $entry := $catalog -}}
{{- $name := required "openrouterCatalog.models[].name is required" $entry.name -}}
{{- $upstream := required "openrouterCatalog.models[].upstreamModel is required" $entry.upstreamModel -}}
{{- if hasKey $catalogUpstreams $upstream }}{{- fail (printf "OpenRouter upstream model %q is duplicated" $upstream) }}{{- end -}}
{{- if hasKey $catalogNames $name }}{{- fail (printf "OpenRouter public model name %q is duplicated" $name) }}{{- end -}}
{{- $_ := set $catalogUpstreams $upstream true -}}
{{- $_ := set $catalogNames $name true -}}
{{- end -}}
{{- range $upstream := $exclusions -}}
{{- if not (hasKey $catalogUpstreams $upstream) }}{{- fail (printf "openrouterCatalog.excludedModels contains unknown upstream model %q" $upstream) }}{{- end -}}
{{- end -}}
{{- $clientModels := .Values.guardrails.llmPolicyEngine.models | default list -}}
{{- $clientNames := dict -}}
{{- range $model := $clientModels -}}
{{- $name := required "guardrails.llmPolicyEngine.models[].name is required" $model.name -}}
{{- if hasKey $clientNames $name }}{{- fail (printf "model name %q is duplicated" $name) }}{{- end -}}
{{- $_ := set $clientNames $name true -}}
{{- end -}}
{{- $effective := list -}}
{{- if .Values.openrouterCatalog.enabled -}}
{{- range $entry := $catalog -}}
{{- if and (not (has $entry.upstreamModel $exclusions)) (not (hasKey $clientNames $entry.name)) -}}
{{- $mode := include "infra-agentgateway.piiMode" $entry -}}
{{- $model := dict "name" $entry.name "provider" "Openrouter" "model" $entry.upstreamModel "baseURL" "https://openrouter.ai/api/v1" "authSecret" "infra-agentgateway-secret" "piiMode" $mode "contentTracingEnabled" true "piiReroute" (ne $mode "disabled") -}}
{{- range $field := list "attachmentMode" "imageForwarding" "faceProtectionEnabled" "attachments" "supportsImages" -}}
{{- if hasKey $entry $field -}}
{{- $_ := set $model $field (get $entry $field) -}}
{{- end -}}
{{- end -}}
{{- $effective = append $effective $model -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $model := $clientModels }}{{- $effective = append $effective $model }}{{- end -}}
{{- $effective | toYaml -}}
{{- end -}}

{{- define "infra-agentgateway.effectiveRoles" -}}
{{- $roles := .Values.authKeycloak.agentgatewayClientRoles | default list | uniq -}}
{{- if .Values.openrouterCatalog.enabled -}}
{{- $excluded := .Values.openrouterCatalog.excludedModels | default list -}}
{{- range $entry := .Values.openrouterCatalog.models | default list -}}
{{- if not (has $entry.upstreamModel $excluded) -}}
{{- $roles = append $roles (printf "model:%s:invoke" $entry.name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $roles | uniq | toYaml -}}
{{- end -}}
{{/* Only selected native destinations opt into the new trusted identity contract. */}}
{{- define "infra-agentgateway.hasContextforgeRoutes" -}}
{{- if (index .Values "mcp-servers").enabled -}}
{{- range include "infra-agentgateway.effectiveMcpServers" . | fromYamlArray -}}
{{- if and (hasKey . "contextforge") (has .name (index $.Values "mcp-servers").contextforgeRoutesEnabled) -}}true{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- define "infra-agentgateway.inspectionGateway" -}}
{{ ternary "copilot-forward-proxy" "infra-agentgateway-gateway" .Values.aiGateway.copilotProxy.enabled }}
{{- end -}}

{{- define "infra-agentgateway.inspectionBufferSize" -}}
{{- $size := int .Values.guardrails.llmPolicyEngine.maxBufferSize -}}
{{- if .Values.docling.enabled }}{{ $size = 67108864 }}{{ end -}}
{{- $self := .Values.aiGateway.selfHosted -}}
{{- if and $self.enabled $self.transcription.enabled }}{{ $size = max $size $self.transcription.maxRequestBytes }}{{ end -}}
{{- if and $self.enabled (hasKey $self.runtimes "vad-general") }}{{ $size = max $size 27262976 }}{{ end -}}
{{- $size -}}
{{- end -}}

{{- define "infra-agentgateway.providerInspectionListeners" -}}
{{- range include "infra-agentgateway.aiBindings" . | fromJsonArray }}
{{- if .inspect }}
- name: inspect-{{ .id }}
  port: 443
  hostname: {{ .host | quote }}
  protocol: HTTPS
  tls:
    mode: Terminate
    options: {agentgateway.dev/tls-certificate-source: DYNAMIC_CA}
    certificateRefs: [{kind: Secret, name: {{ $.Values.aiGateway.proxy.signerSecretName | quote }}}]
  allowedRoutes: {namespaces: {from: Same}, kinds: [{group: gateway.networking.k8s.io, kind: HTTPRoute}]}
{{- end }}
{{- end }}
{{- end -}}
