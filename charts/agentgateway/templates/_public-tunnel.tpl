{{- define "infra-agentgateway.publicTunnelBlockedCIDRs" -}}
{{- $special := list "::/0" "0.0.0.0/8" "10.0.0.0/8" "100.64.0.0/10" "127.0.0.0/8" "169.254.0.0/16" "172.16.0.0/12" "192.0.0.0/24" "192.0.2.0/24" "192.31.196.0/24" "192.52.193.0/24" "192.88.99.0/24" "192.168.0.0/16" "192.175.48.0/24" "198.18.0.0/15" "198.51.100.0/24" "203.0.113.0/24" "224.0.0.0/4" "240.0.0.0/4" -}}
{{- concat $special .Values.aiGateway.publicPassthrough.blockedCIDRs | uniq | sortAlpha | toJson -}}
{{- end -}}

{{/* Include configured destinations even when the corresponding route is disabled. */}}
{{- define "infra-agentgateway.publicTunnelReservedHosts" -}}
{{- $provider := include "infra-agentgateway.copilotProfile" . | fromJson -}}
{{- $mcp := index .Values "mcp-servers" -}}
{{- $hosts := concat $provider.inspectionHosts $provider.subscriptionHosts $provider.modelsOnlyHosts $provider.reservedHosts $mcp.approvedHosts (list
  "api.openai.com" "chatgpt.com" "api.anthropic.com" "generativelanguage.googleapis.com" "openrouter.ai" "api.deepseek.com"
  $provider.inline.host .Values.aiGateway.copilotProxy.hostname .Values.aiGateway.proxy.hostname .Values.infraAgentgatewayWrapper.hostname) -}}
{{- if not .Values.aiGateway.copilotProxy.githubApiPassthrough }}{{ $hosts = append $hosts $provider.signInHost }}{{ end -}}
{{- range $group := list "external-api-providers" "external-subscription-providers" "self-hosted-api-providers" -}}
{{- range index $.Values $group -}}
{{- with .upstreamURL -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}
{{- range .models -}}
{{- with .upstreamURL -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $native := .Values.aiGateway.selfHosted -}}
{{- range concat (values $native.runtimes) (list $native.transcription $native.document) -}}
{{- with .upstreamURL -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}
{{- end -}}
{{- with (.Values.docling.external | default dict).url -}}{{- $hosts = append $hosts (first (splitList ":" (urlParse .).host)) -}}{{- end -}}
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
