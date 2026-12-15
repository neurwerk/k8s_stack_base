{{/* Include configured destinations even when the corresponding route is disabled. */}}
{{- define "infra-agentgateway.publicTunnelReservedHosts" -}}
{{- $cfg := .Values.aiGateway.copilotProxy -}}
{{- $mcp := index .Values "mcp-servers" -}}
{{- $hosts := concat $cfg.inferenceHosts $mcp.approvedHosts (list
  "api.github.com" "api.githubcopilot.com" "api.individual.githubcopilot.com"
  "api.business.githubcopilot.com" "api.enterprise.githubcopilot.com"
  "copilot-proxy.githubusercontent.com" "proxy.business.githubcopilot.com" "proxy.individual.githubcopilot.com"
  "api.openai.com" "chatgpt.com" "api.anthropic.com" "generativelanguage.googleapis.com" "openrouter.ai"
  $cfg.hostname .Values.aiGateway.proxy.hostname .Values.infraAgentgatewayWrapper.hostname) -}}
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
{{- if has . (prepend $cfg.inferenceHosts "api.github.com") -}}{{- fail "blockedHosts conflicts with an inspected Copilot listener" -}}{{- end -}}
{{- end -}}
{{- $reserved := list -}}
{{- range concat $hosts $.Values.aiGateway.publicPassthrough.blockedHosts | compact -}}
{{- $reserved = append $reserved (trimSuffix "." (lower .)) -}}
{{- end -}}
{{- range $.Values.aiGateway.publicPassthrough.reviewedHosts -}}
{{- if has . $reserved -}}{{- fail "reviewedHosts cannot include a reserved or blocked hostname" -}}{{- end -}}
{{- end -}}
{{- $reserved | uniq | sortAlpha | toJson -}}
{{- end -}}
