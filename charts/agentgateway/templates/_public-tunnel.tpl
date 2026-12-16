{{/* Include configured destinations even when the corresponding route is disabled. */}}
{{- define "infra-agentgateway.publicTunnelReservedHosts" -}}
{{- $provider := include "infra-agentgateway.copilotProfile" . | fromJson -}}
{{- $mcp := index .Values "mcp-servers" -}}
{{- $hosts := concat $provider.inspectionHosts $provider.subscriptionHosts $provider.modelsOnlyHosts $provider.reservedHosts $mcp.approvedHosts (list
  "api.openai.com" "chatgpt.com" "api.anthropic.com" "generativelanguage.googleapis.com" "openrouter.ai"
  .Values.aiGateway.copilotProxy.hostname .Values.aiGateway.proxy.hostname .Values.infraAgentgatewayWrapper.hostname) -}}
{{- range $group := list "external-api-providers" "external-subscription-providers" "self-hosted-api-providers" -}}
{{- range index $.Values $group -}}
{{- with .upstreamURL -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $catalog := $mcp.catalog -}}
{{- $presets := .Files.Get "catalog/presets.yaml" | fromYaml -}}
{{- $servers := $catalog.custom -}}
{{- range $id, $selection := $catalog.presets -}}
{{- $servers = append $servers (mergeOverwrite (deepCopy (index $presets $id)) (deepCopy $selection)) -}}
{{- end -}}
{{- range $servers -}}
{{- with .host -}}{{- $hosts = append $hosts . -}}{{- end -}}
{{- with .registration -}}{{- with .upstream_url -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}{{- end -}}
{{- end -}}
{{- range $.Values.aiGateway.publicPassthrough.blockedHosts -}}
{{- if has . $provider.inspectionHosts -}}{{- fail "blockedHosts conflicts with an inspected Copilot listener" -}}{{- end -}}
{{- end -}}
{{- $reserved := list -}}
{{- range concat $hosts $.Values.aiGateway.publicPassthrough.blockedHosts | compact -}}
{{- $reserved = append $reserved (trimSuffix "." (lower .)) -}}
{{- end -}}
{{- if and .Values.aiGateway.copilotProxy.githubApiPassthrough (has $provider.signInHost $reserved) -}}
{{- fail "githubApiPassthrough conflicts with a reserved or blocked hostname" -}}
{{- end -}}
{{- range $.Values.aiGateway.publicPassthrough.reviewedHosts -}}
{{- if has . $reserved -}}{{- fail "reviewedHosts cannot include a reserved or blocked hostname" -}}{{- end -}}
{{- end -}}
{{- $reserved | uniq | sortAlpha | toJson -}}
{{- end -}}
