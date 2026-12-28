{{- define "infra-agentgateway.aiCatalog" -}}
{{- $bindings := include "infra-agentgateway.aiBindings" . | fromJsonArray }}
{{- $revision := include "infra-agentgateway.aiRevision" . }}
{{- $profileMap := .Files.Get "catalog/ai-profiles.yaml" | fromYaml }}
{{- $selfHosted := .Values.aiGateway.selfHosted }}
{{- $profiles := list }}
{{- range $id := keys $profileMap | sortAlpha }}
{{- if hasPrefix "github-copilot-" $id }}
{{- $selected := false }}
{{- range $bindings }}{{ if and .copilot (has $id .profiles) }}{{ $selected = true }}{{ end }}{{ end }}
{{- if not $selected }}{{ continue }}{{ end }}
{{- end }}
{{- $row := get $profileMap $id }}
{{- $profile := pick $row "revision" "limitations" }}
{{- $operations := list }}
{{- range $row.operations }}
{{- $operations = append $operations (pick . "id" "support" "restoration_scope" "limitations" "evidence_ref" "verified_at") }}
{{- end }}
{{- $_ := set $profile "operations" $operations }}
{{- if and (eq $id "nemotron-diarization-stream-v1") $selfHosted.enabled (hasKey $selfHosted.runtimes "diarization-general") }}
{{- $settings := get $selfHosted.runtimes "diarization-general" }}
{{- $access := "Only the designated managed API key principal can connect." }}
{{- if eq ($settings.sessionOwnership | default "") "gateway-principal" }}
{{- $access = "Eligible signed-in identities and personal API keys can connect with the model grant; sessions are scoped to the verified principal." }}
{{- if $settings.principalId }}{{ $access = printf "%s The designated managed principal can also connect." $access }}{{ end }}
{{- end }}
{{- $endpoint := printf "GET wss://%s/self-hosted/api/v1/audio/diarization/stream (WebSocket upgrade, protocol version 1)." $.Values.infraAgentgatewayWrapper.hostname }}
{{- $_ := set $profile "limitations" (concat $profile.limitations (list $endpoint $access)) }}
{{- end }}
{{- $_ := set $profile "id" $id }}
{{- $profiles = append $profiles $profile }}
{{- end }}
{{- $profiles = append $profiles (dict "id" "mcp-streamable-http-v1" "revision" "1" "operations" (list (dict "id" "exchange" "support" "unknown" "restoration_scope" "request" "limitations" (list "Stateless MCP exchanges; each configured integration requires qualification."))) "limitations" (list "Stateful sessions are unsupported.")) }}
{{- $profiles = append $profiles (dict "id" "openai-model-discovery-v1" "revision" "1" "operations" (list (dict "id" "list" "support" "unknown" "restoration_scope" "none" "limitations" (list "GET /v1/models only.")) (dict "id" "retrieve" "support" "unknown" "restoration_scope" "none" "limitations" (list "GET /v1/models/{model} only."))) "limitations" (list "Configured, permission-filtered models only; discovery does not grant invocation.")) }}
{{- $catalog := dict "schema_version" 3 "policy_revision" $revision "profiles" $profiles "self-hosted-api-providers" list "external-api-providers" list "external-subscription-providers" list "mcp-servers" list }}
{{- $origin := printf "https://%s" .Values.infraAgentgatewayWrapper.hostname }}
{{- $endpoints := dict }}{{- $destinationKeys := dict }}{{- $entryIds := dict }}
{{- $projected := list }}
{{- if (include "infra-agentgateway.copilotProfile" . | fromJson).inspectionHosts }}
{{- $id := "copilot-forward-proxy" }}
{{- $route := dict "id" $id "url" (printf "http://%s:3128" .Values.aiGateway.copilotProxy.hostname) "entry_mode" "forward_proxy" "caller_auth_modes" (list "proxy_basic") "identity_header" "Proxy-Authorization" "provider_credential_source" "override" }}
{{- $_ := set $endpoints $id $route }}
{{- $hasContent := false }}
{{- range $bindings }}{{ if .copilot }}{{ $hasContent = true }}{{ end }}{{ end }}
{{- if not $hasContent }}
{{- $_ := set $catalog "external-subscription-providers" (list (dict "id" $id "provider_id" "github-copilot" "display_name" "GitHub Copilot" "routes" (list $route) "destinations" list "global_credential_status" "disabled")) }}
{{- $_ := set $entryIds $id true }}
{{- end }}
{{- end }}
{{- range $binding := $bindings }}
{{- if hasKey $entryIds $binding.id }}{{ fail "catalog entry IDs must be globally unique" }}{{ end }}
{{- $_ := set $entryIds $binding.id true }}
{{- $routes := list }}{{- $destinations := list }}
{{- if $binding.copilot }}{{ $routes = list (get $endpoints "copilot-forward-proxy") }}{{ end }}
{{- if $binding.api }}
{{- $_ := required "API catalog endpoints require infraAgentgatewayWrapper.hostname" $.Values.infraAgentgatewayWrapper.hostname }}
{{- range $entry := $binding.apiEntries }}
{{- $id := $entry.id }}
{{- $path := printf "%s/v1%s" $entry.prefix (ternary "/chat/completions" "" ($binding.aggregateChat | default false)) }}
{{- $route := dict "id" $id "url" (printf "%s%s" $origin $path) "entry_mode" "api" "caller_auth_modes" (list "neurwerk_bearer" "oidc_bearer") "identity_header" (ternary "Authorization-Neurwerk" "Authorization" (eq $entry.source "override")) "provider_credential_source" $entry.source }}
{{- $routes = append $routes $route }}{{- $_ := set $endpoints $id $route }}
{{- end }}
{{- end }}
{{- if $binding.inspect }}
{{- $id := "forward-proxy" }}
{{- $url := printf "https://%s:%d" $.Values.aiGateway.proxy.hostname (int $.Values.aiGateway.proxy.publicPort) }}
{{- if not $.Values.aiGateway.proxy.enabled }}{{ $url = printf "http://%s:3128" $.Values.aiGateway.copilotProxy.hostname }}{{ end }}
{{- $route := dict "id" $id "url" $url "entry_mode" "forward_proxy" "caller_auth_modes" (list "proxy_basic") "identity_header" "Proxy-Authorization" "provider_credential_source" "override" }}
{{- $routes = append $routes $route }}{{- $_ := set $endpoints $id $route }}
{{- end }}
{{- range $model := $binding.models }}
{{- $modes := list }}
{{- range $source := $model.credentialSources }}
{{- $permissions := list }}
{{- if eq $source "global" }}{{ $permissions = list (printf "provider:%s:global-use" $binding.providerId) }}{{ end }}
{{- $modes = append $modes (dict "source" $source "required_permissions" $permissions) }}
{{- end }}
{{- $profileIds := $model.profiles | default $binding.profiles }}
{{- if or $binding.discovery $binding.aggregateChat }}{{ $profileIds = append $profileIds "openai-model-discovery-v1" }}{{ end }}
{{/* Keep the configured route when its global key is missing. Only effective modes permit use. */}}
{{- $modelEndpoints := list }}
{{- range $route := $routes }}{{ if has $route.provider_credential_source $model.configuredCredentialSources }}{{ $modelEndpoints = append $modelEndpoints $route.id }}{{ end }}{{ end }}
{{- $destination := dict "id" $model.name "kind" "model" "display_name" $model.displayName "endpoint_ids" $modelEndpoints "profile_ids" $profileIds "required_permissions" (get $binding.modelBindings $model.name).required_permissions "credential_modes" $modes "provider_id" $binding.providerId }}
{{- $destinations = append $destinations $destination }}{{- $_ := set $destinationKeys (printf "model:%s" $model.name) true }}
{{- if $binding.aggregateChat }}
{{- $projected = append $projected $model.name }}
{{- end }}
{{- end }}
{{- $owner := dict "id" $binding.id "provider_id" $binding.providerId "display_name" $binding.displayName "routes" $routes "destinations" $destinations }}
{{/* Published configuration status does not establish runtime credential readiness. */}}
{{- $globalStatus := "disabled" }}
{{- if has "global" ($binding.configuredCredentialSources | default $binding.credentialSources) }}
{{- $globalStatus = ternary "configured" "missing" (has "global" $binding.credentialSources) }}
{{- end }}
{{- $_ := set $owner "global_credential_status" $globalStatus }}
{{- $_ := set $catalog $binding.group (append (get $catalog $binding.group) $owner) }}
{{- end }}
{{- if .Values.aiGateway.selfHosted.enabled }}
{{- $url := printf "%s/self-hosted/api/v1" $origin }}
{{- $nativeOwners := dict }}
{{- range $binding := include "infra-agentgateway.selfHostedNativeBindings" . | fromJsonArray }}
{{- $ownerId := $binding.owner | default $binding.id }}
{{- if not (hasKey $nativeOwners $ownerId) }}
{{- $destination := dict "id" $binding.destination "kind" "model" "display_name" $binding.label "endpoint_ids" list "profile_ids" list "required_permissions" $binding.requiredPermissions "credential_modes" (list (dict "source" "none" "required_permissions" list)) "provider_id" nil }}
{{- $_ := set $nativeOwners $ownerId (dict "id" $ownerId "provider_id" nil "display_name" $binding.label "routes" list "destinations" (list $destination)) }}
{{- $_ := set $destinationKeys (printf "model:%s" $binding.destination) true }}
{{- $projected = append $projected $binding.destination }}
{{- end }}
{{- $owner := get $nativeOwners $ownerId }}
{{- $destination := first $owner.destinations }}
{{- $operations := $binding.operations }}
{{- if $binding.catalogPath }}{{ $operations = list (dict "path" $binding.catalogPath) }}{{ end }}
{{- range $index, $operation := $operations }}
{{- $id := printf "api-%s" $binding.id }}
{{- if $index }}{{ $id = printf "%s-%s" $id $operation.id }}{{ end }}
{{- $legacyDiarization := and ($operation.websocket | default false) (ne ($binding.sessionOwnership | default "") "gateway-principal") }}
{{- $authModes := ternary (list "neurwerk_bearer") (list "neurwerk_bearer" "oidc_bearer") $legacyDiarization }}
{{- $route := dict "id" $id "url" (printf "%s%s" $url $operation.path) "entry_mode" "api" "caller_auth_modes" $authModes "identity_header" "Authorization" "provider_credential_source" "none" }}
{{- $_ := set $endpoints $id $route }}
{{- $_ := set $owner "routes" (append $owner.routes $route) }}
{{- $_ := set $destination "endpoint_ids" (append $destination.endpoint_ids $id) }}
{{- $_ := set $destination "profile_ids" (append $destination.profile_ids ($operation.profile | default $binding.profile) | uniq) }}
{{- end }}
{{- if eq $binding.id "whisper" }}{{ $_ := set $destination "profile_ids" (append $destination.profile_ids "openai-model-discovery-v1") }}{{ end }}
{{- end }}
{{- range $id := keys $nativeOwners | sortAlpha }}
{{- $_ := set $entryIds $id true }}
{{- $_ := set $catalog "self-hosted-api-providers" (append (get $catalog "self-hosted-api-providers") (get $nativeOwners $id)) }}
{{- end }}
{{- $route := dict "id" "api-self-hosted" "url" $url "entry_mode" "api" "caller_auth_modes" (list "neurwerk_bearer" "oidc_bearer") "identity_header" "Authorization" "provider_credential_source" "none" "projection_destination_ids" ($projected | sortAlpha) }}
{{- $_ := set $endpoints "api-self-hosted" $route }}{{- $_ := set $entryIds "self-hosted" true }}
{{- $_ := set $catalog "self-hosted-api-providers" (append (get $catalog "self-hosted-api-providers") (dict "id" "self-hosted" "provider_id" nil "display_name" "Self-hosted API" "routes" (list $route) "destinations" list)) }}
{{- end }}
{{- $mcp := index .Values "mcp-servers" }}
{{- if and $mcp.enabled .Values.externalGateway.enabled }}
{{- range $server := include "infra-agentgateway.effectiveMcpServers" . | fromYamlArray }}
{{- if or (not $server.contextforge) (has $server.name $mcp.contextforgeRoutesEnabled) }}
{{- $id := printf "mcp-%s" $server.name }}
{{- if hasKey $entryIds $id }}{{ fail "catalog entry IDs must be globally unique" }}{{ end }}
{{- $_ := set $entryIds $id true }}
{{- $route := dict "id" $id "url" (printf "%s/mcp/%s" $origin $server.name) "entry_mode" "api" "caller_auth_modes" (list "neurwerk_bearer" "oidc_bearer") "identity_header" "Authorization" "provider_credential_source" "none" }}
{{- $destination := dict "id" $server.name "kind" "mcp" "display_name" ($server.displayName | default $server.name) "endpoint_ids" (list $id) "profile_ids" (list "mcp-streamable-http-v1") "required_permissions" (list "llm:invoke" (printf "mcp:%s:invoke" $server.name)) "credential_modes" (list (dict "source" "none" "required_permissions" (list))) "provider_id" nil }}
{{- $key := printf "mcp:%s" $server.name }}
{{- if hasKey $destinationKeys $key }}{{ fail "duplicate catalog destination" }}{{ end }}
{{- $_ := set $destinationKeys $key true }}{{- $_ := set $endpoints $id $route }}
{{- $_ := set $catalog "mcp-servers" (append (get $catalog "mcp-servers") (dict "id" $id "provider_id" nil "display_name" $destination.display_name "routes" (list $route) "destinations" (list $destination))) }}
{{- end }}
{{- end }}
{{- end }}
{{- $providerCount := add (len (get $catalog "self-hosted-api-providers")) (len (get $catalog "external-api-providers")) (len (get $catalog "external-subscription-providers")) }}
{{- if or (gt $providerCount 256) (gt (len $endpoints) 256) (gt (len $destinationKeys) 500) (gt (len $profiles) 128) }}{{ fail "effective gateway catalog exceeds limits: 256 providers, 256 unique endpoints, 500 destinations, 128 profiles" }}{{ end }}
{{- $_ := set $catalog "catalog_revision" (sha256sum (toJson $catalog)) }}
{{- if gt (len (toJson $catalog)) 1048576 }}{{ fail "gateway catalog exceeds 1 MiB document limit" }}{{ end }}
{{- $catalog | toJson -}}
{{- end -}}
