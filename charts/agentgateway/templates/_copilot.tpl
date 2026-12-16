{{/* Compile the reviewed provider and client rules once for all gateway policies. */}}
{{- define "infra-agentgateway.copilotProfile" -}}
{{- if not (hasKey . "_copilotProfile") -}}
{{- $cfg := .Values.aiGateway.copilotProxy -}}
{{- $provider := .Files.Get "catalog/providers/github-copilot.yaml" | fromYaml -}}
{{- $hosts := $cfg.inferenceHosts -}}
{{- if $cfg.githubApiPassthrough -}}
{{- if not (and $cfg.enabled .Values.aiGateway.publicPassthrough.enabled) -}}
{{- fail "githubApiPassthrough requires the shared proxy and publicPassthrough" -}}
{{- end -}}
{{- else -}}
{{- $hosts = prepend $hosts $provider.signInHost -}}
{{- end -}}
{{- $_ := set $provider "inspectionHosts" $hosts -}}
{{- $ids := list -}}
{{- $stripVersions := list -}}
{{- $discard := $provider.discardHeaders -}}
{{- $discoveryOnly := $provider.discovery.discardHeaders -}}
{{- range $name := $provider.clients -}}
{{- $client := $.Files.Get (printf "catalog/clients/%s.yaml" $name) | fromYaml -}}
{{- $ids = concat $ids $client.integrationIds -}}
{{- if $client.stripUnsupportedEditorVersion }}{{ $stripVersions = concat $stripVersions $client.integrationIds }}{{ end -}}
{{- $discard = concat $discard ($client.discardHeaders | default list) -}}
{{- $discoveryOnly = concat $discoveryOnly ($client.discoveryOnlyHeaders | default list) -}}
{{- end -}}
{{- if ne (len $ids) (len (uniq $ids)) }}{{ fail "duplicate Copilot client integration ID" }}{{ end -}}
{{- $_ := set $provider "integrationIds" $ids -}}
{{- $_ := set $provider "stripVersions" $stripVersions -}}
{{- $_ := set $provider "discardHeaders" (uniq $discard) -}}
{{- $_ := set $provider.discovery "discardHeaders" (uniq $discoveryOnly) -}}
{{- $_ := set . "_copilotProfile" ($provider | mustToJson) -}}
{{- end -}}
{{- get . "_copilotProfile" -}}
{{- end -}}

{{- define "infra-agentgateway.copilotCredential" -}}
{{- $provider := include "infra-agentgateway.copilotProfile" .root | fromJson -}}
("authorization" in request.headers && size(request.headers.raw()["authorization"]) == 1 && size(request.headers["authorization"]) <= 8192 && request.headers["authorization"].matches({{ ternary `^token [A-Za-z0-9._~-]+$` `^Bearer [A-Za-z0-9._~+/:;=-]+$` (eq .host $provider.signInHost) | toJson }}))
{{- end -}}
