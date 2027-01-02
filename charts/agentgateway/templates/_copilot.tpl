{{/* Catalog files are chart inputs, not values; Helm's values schema never sees them. */}}
{{- define "infra-agentgateway.profileFields" -}}
{{- if or (not (kindIs "map" .data)) (not (deepEqual (keys .data | sortAlpha) (sortAlpha .fields))) -}}
{{- fail (printf "missing or unknown fields in %s" .name) -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.profileList" -}}
{{- $items := .items -}}
{{- if or (not (kindIs "slice" $items)) (empty $items) (gt (len $items) (.limit | default 16)) (ne (len $items) (len (uniq $items))) -}}
{{- fail (printf "%s requires a bounded list of unique values" .name) -}}
{{- end -}}
{{- range $items -}}
{{- if or (not (kindIs "string" .)) (gt (len .) ($.length | default 64)) (not (regexMatch $.pattern .)) -}}
{{- fail (printf "invalid value in %s" $.name) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.versionPattern" -}}
{{- if or (not (kindIs "string" .)) (gt (len .) 256) (not (hasPrefix "^" (trimPrefix "(?i)" .))) (not (hasSuffix "$" .)) (mustRegexMatch . "") -}}
{{- fail "compatibility versions require a bounded, anchored pattern rejecting empty values" -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.validateCopilotProvider" -}}
{{- $p := .provider -}}
{{- include "infra-agentgateway.profileFields" (dict "name" "Copilot provider" "data" $p "fields" (list "signInHost" "subscriptionHosts" "modelsOnlyHosts" "inline" "reservedSuggestionModels" "reservedHosts" "clients" "discardHeaders" "discovery" "websocketControls")) -}}
{{- include "infra-agentgateway.profileFields" (dict "name" "Copilot inline" "data" $p.inline "fields" (list "host" "engine")) -}}
{{- if not (and (kindIs "slice" $p.reservedSuggestionModels) $p.reservedSuggestionModels) }}{{ fail "Copilot requires reserved suggestion models" }}{{ end -}}
{{- $suggestions := prepend $p.reservedSuggestionModels $p.inline.engine -}}
{{- include "infra-agentgateway.profileList" (dict "name" "Copilot suggestion models" "items" $suggestions "pattern" `^[A-Za-z0-9][A-Za-z0-9._-]*$` "length" 104) -}}
{{- $_ := set $p "suggestionModels" $suggestions -}}
{{- $d := $p.discovery -}}
{{- include "infra-agentgateway.profileFields" (dict "name" "Copilot discovery" "data" $d "fields" (list "signInPaths" "modelPaths" "subscriptionPaths" "apiVersionPattern" "discardHeaders" "subscriptionDiscardHeaders")) -}}
{{- include "infra-agentgateway.versionPattern" $d.apiVersionPattern -}}
{{- if not (kindIs "slice" $p.clients) }}{{ fail "clients must be a list" }}{{ end -}}
{{- if $p.clients }}{{ include "infra-agentgateway.profileList" (dict "name" "clients" "items" $p.clients "pattern" `^[a-z0-9][a-z0-9-]{0,47}$`) }}{{ end -}}
{{- $hosts := concat (list $p.signInHost $p.inline.host) $p.subscriptionHosts $p.modelsOnlyHosts $p.reservedHosts -}}
{{- include "infra-agentgateway.profileList" (dict "name" "provider origins" "items" $hosts "pattern" `^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$` "length" 253 "limit" 64) -}}
{{- $inference := list -}}
{{- range .profiles -}}
{{- if has "Copilot" (.providers | default list) }}{{ $inference = append $inference (.proxyPath | default .path) }}{{ end -}}
{{- end -}}
{{- range $paths := list $d.signInPaths (concat $d.modelPaths $d.subscriptionPaths) -}}
{{- include "infra-agentgateway.profileList" (dict "name" "discovery paths" "items" $paths "pattern" `^(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)+$` "length" 256) -}}
{{- range $paths }}{{ if has . $inference }}{{ fail "discovery cannot own an inference path" }}{{ end }}{{ end -}}
{{- end -}}
{{- include "infra-agentgateway.profileList" (dict "name" "websocketControls" "items" $p.websocketControls "pattern" `^(editor-version|editor-plugin-version|copilot-integration-id|x-github-api-version|openai-intent|x-initiator|openai-beta)$`) -}}
{{- end -}}

{{/* Use the same bounded subscription model for dispatch and disconnect accounting. */}}
{{- define "infra-agentgateway.copilotSubscriptionModel" -}}
{{- $provider := include "infra-agentgateway.copilotProfile" .root | fromJson -}}
{{- $reserved := $provider.suggestionModels -}}
{{- range .binding.models -}}
{{- if ne .name $.binding.subscription -}}
{{- $reserved = append $reserved .upstreamModel -}}
{{- if regexMatch `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` .name }}{{ $reserved = append $reserved .name }}{{ end -}}
{{- end -}}
{{- end -}}
{{- if gt (len (toJson (uniq $reserved))) 14000 }}{{ fail "reserved Copilot aliases exceed the model authorization budget" }}{{ end -}}
c.requested_model == c.resolved_model &&
c.resolved_model.matches("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$") &&
!(c.resolved_model in {{ $reserved | uniq | toJson }})
{{- end -}}

{{/* Compile the reviewed provider and client rules once for all gateway policies. */}}
{{- define "infra-agentgateway.copilotProfile" -}}
{{- if not (hasKey . "_copilotProfile") -}}
{{- $cfg := .Values.aiGateway.copilotProxy -}}
{{- $provider := .Files.Get "catalog/providers/github-copilot.yaml" | fromYaml -}}
{{- include "infra-agentgateway.validateCopilotProvider" (dict "provider" $provider "profiles" (.Files.Get "catalog/ai-profiles.yaml" | fromYaml)) -}}
{{- $hosts := list -}}
{{- if and $cfg.enabled $cfg.inferenceHosts -}}
{{- $hosts = $cfg.inferenceHosts -}}
{{- end -}}
{{- if $cfg.githubApiPassthrough -}}
{{- if not .Values.aiGateway.proxy.challenge }}{{ fail "githubApiPassthrough requires proxy.challenge to verify the CONNECT destination" }}{{ end -}}
{{- if not (and $hosts .Values.aiGateway.publicPassthrough.enabled) -}}
{{- fail "githubApiPassthrough requires selected Copilot hosts and publicPassthrough.enabled" -}}
{{- end -}}
{{- else if $hosts -}}
{{- $hosts = prepend $hosts $provider.signInHost -}}
{{- end -}}
{{- $_ := set $provider "inspectionHosts" $hosts -}}
{{- $clients := list -}}
{{- $remove := list -}}
{{- range $name := $provider.clients -}}
{{- $client := $.Files.Get (printf "catalog/clients/%s.yaml" $name) | fromYaml -}}
{{- include "infra-agentgateway.profileFields" (dict "name" $name "data" $client "fields" (list "discardHeaders")) -}}
{{- include "infra-agentgateway.profileList" (dict "name" "client discardHeaders" "items" $client.discardHeaders "pattern" `^(x-|vscode-|editor-)[a-z0-9-]+$`) -}}
{{- $clients = append $clients $client -}}
{{- $remove = concat $remove $client.discardHeaders -}}
{{- end -}}
{{- $discard := concat $provider.discardHeaders $provider.discovery.discardHeaders $provider.discovery.subscriptionDiscardHeaders (uniq $remove) -}}
{{- include "infra-agentgateway.profileList" (dict "name" "discovery discardHeaders" "items" $discard "pattern" `^[a-z][a-z0-9-]*$` "limit" 128) -}}
{{- range $discard -}}
{{- if or (has . (list "authorization" "proxy-authorization" "x-api-key" "api-key" "x-goog-api-key" "authorization-neurwerk" "host" "cookie" "accept" "user-agent" "transfer-encoding" "editor-version" "editor-plugin-version" "copilot-integration-id" "x-github-api-version")) (hasPrefix "x-neurwerk-" .) (hasPrefix "x-agentgateway-" .) -}}
{{- fail "discard-only metadata conflicts with a protected or negotiated header" -}}
{{- end -}}
{{- end -}}
{{- $_ := set $provider "clients" $clients -}}
{{- $_ := set $provider "clientRemovals" (uniq $remove) -}}
{{- $_ := set . "_copilotProfile" ($provider | mustToJson) -}}
{{- end -}}
{{- get . "_copilotProfile" -}}
{{- end -}}

{{/* Extra client metadata is accepted only on the way to extProc. Neither
discovery nor a WebSocket provider connection forwards arbitrary extensions. */}}
{{- define "infra-agentgateway.clientMetadata" -}}
(h.matches("^(x-|editor-|copilot-|vscode-)[a-z0-9-]{1,64}$") &&
 !h.startsWith("x-neurwerk-") && !h.startsWith("x-agentgateway-"))
{{- end -}}

{{- define "infra-agentgateway.copilotCredential" -}}
{{- $provider := include "infra-agentgateway.copilotProfile" .root | fromJson -}}
("authorization" in request.headers && size(request.headers.raw()["authorization"]) == 1 && size(request.headers["authorization"]) <= 8192 && request.headers["authorization"].matches({{ ternary `^token [A-Za-z0-9._~-]+$` `^Bearer [A-Za-z0-9._~+/:;=-]+$` (eq .host $provider.signInHost) | toJson }}))
{{- end -}}
