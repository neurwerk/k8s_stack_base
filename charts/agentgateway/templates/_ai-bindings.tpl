{{- define "infra-agentgateway.aiLabels" -}}
app.kubernetes.io/name: ai-gateway
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: infra-agentgateway
{{- end -}}

{{- define "infra-agentgateway.copilotSubscription" -}}remote/github/copilot/subscription{{- end -}}

{{- define "infra-agentgateway.validateBindingUpstream" -}}
{{- $url := .url -}}
{{- if or (not (kindIs "string" $url)) (not (regexMatch `^https?://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[1-9][0-9]{0,4})?(/[A-Za-z0-9._~/-]*)?$` $url)) -}}
{{- fail (printf "%s upstreamURL must be a fixed HTTP(S) URL without credentials, query or fragment" .field) -}}
{{- end -}}
{{- $parsed := urlParse $url -}}
{{- $host := first (splitList ":" $parsed.host) -}}
{{- $private := regexMatch `^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$` $host -}}
{{- if and (contains ":" $parsed.host) (gt (int (last (splitList ":" $parsed.host))) 65535) -}}
{{- fail (printf "%s upstream port must be at most 65535" .field) -}}
{{- end -}}
{{- if or (eq $host "localhost") (hasSuffix ".localhost" $host) (and (regexMatch `^[0-9.]+$` $host) (not (and .local $private))) -}}
{{- fail (printf "%s upstreamURL requires an approved DNS host or an explicit private local address" .field) -}}
{{- end -}}
{{- if and .privateHttp (eq $parsed.scheme "http") (not $private) -}}
{{- fail (printf "%s upstreamURL requires an explicit private IPv4 address for HTTP" .field) -}}
{{- end -}}
{{- $parsed | toJson -}}
{{- end -}}

{{/* Validated effective bindings feed native routing, v6 admission and Studio. */}}
{{- define "infra-agentgateway.aiBindings" -}}
{{- if not (hasKey . "_gatewayBindings") -}}
{{- $_ := set . "_gatewayBindings" (include "infra-agentgateway.buildAiBindings" .) -}}
{{- end -}}
{{- get . "_gatewayBindings" -}}
{{- end -}}

{{/* Expand only the routing view. Admission keeps the logical ID and the
catalog publishes one set of destinations regardless of the matched origin. */}}
{{- define "infra-agentgateway.routeBindings" -}}
{{- $bindings := include "infra-agentgateway.aiBindings" . | fromJsonArray -}}
{{- range $logical := $bindings -}}
{{- range $origin := $logical.origins -}}
{{- if eq $origin $logical.host }}{{ continue }}{{ end -}}
{{- $binding := deepCopy $logical -}}
{{- $_ := set $binding "host" $origin -}}
{{- $_ := set $binding "upstreamURL" (printf "https://%s" $origin) -}}
{{- $_ := set $binding "routeSuffix" (printf "-%s" (sha256sum $origin | trunc 6)) -}}
{{- range $binding.wsEntries }}{{ $_ := set . "listener" (replace "." "-" $origin) }}{{ end -}}
{{- $bindings = append $bindings $binding -}}
{{- end -}}
{{- end -}}
{{- $bindings | mustToJson -}}
{{- end -}}

{{- define "infra-agentgateway.buildAiBindings" -}}
{{- $cfg := .Values.aiGateway -}}
{{- $copilotProvider := include "infra-agentgateway.copilotProfile" . | fromJson -}}
{{- $effective := list -}}
{{- if ne $cfg.enabled true }}{{ fail "aiGateway.enabled must be true; the unbound gateway has been removed" }}{{ end -}}
{{- if $cfg.enabled -}}
{{- range $key, $_ := $cfg -}}
{{- if not (has $key (list "enabled" "apiPort" "proxy" "copilotProxy" "publicPassthrough" "approvedOidcClients" "selfHosted")) }}{{ fail (printf "unknown or removed aiGateway field %s" $key) }}{{ end -}}
{{- end -}}
{{- if hasKey .Values "mcp" }}{{ fail "root mcp has been removed; use mcp-servers" }}{{ end -}}
{{- $entries := list -}}
{{- range $group := list "self-hosted-api-providers" "external-api-providers" "external-subscription-providers" -}}
{{- $providers := index $.Values $group -}}
{{- if not (kindIs "slice" $providers) }}{{ fail (printf "%s must be a list" $group) }}{{ end -}}
{{- range $entry := $providers -}}
{{- if not (kindIs "map" $entry) }}{{ fail "provider entries must be maps" }}{{ end -}}
{{- range $entry.models }}{{ $_ := include "infra-agentgateway.piiMode" . }}{{ end -}}
{{- range $key, $_ := $entry -}}
{{- if not (has $key (list "id" "enabled" "displayName" "providerId" "provider" "upstreamURL" "credentialSources" "authSecret" "routes" "billingMode" "profiles" "websocket" "models" "catalogModels" "localReroute" "normalizeStreamCreated" "attachments")) }}{{ fail (printf "unsupported provider field %s" $key) }}{{ end -}}
{{- end -}}
{{- $copy := deepCopy $entry -}}
{{- $_ := set $copy "group" $group -}}
{{- $entries = append $entries $copy -}}
{{- end -}}
{{- end -}}
{{- if gt (len $entries) 256 }}{{ fail "provider configuration supports at most 256 aggregate entries" }}{{ end -}}
{{- if and $entries (not $.Values.guardrails.llmPolicyEngine.enabled) }}{{ fail "model bindings require guardrails.llmPolicyEngine.enabled" }}{{ end -}}
{{- if and $copilotProvider.inspectionHosts (not $.Values.guardrails.llmPolicyEngine.enabled) }}{{ fail "Copilot discovery requires guardrails.llmPolicyEngine.enabled" }}{{ end -}}
{{- $ports := list (int $.Values.infraAgentgatewayWrapper.ports.service.http) 443 15000 15020 15021 -}}
{{- if not (kindIs "bool" $cfg.proxy.challenge) }}{{ fail "aiGateway.proxy.challenge must be boolean" }}{{ end -}}
{{- if $cfg.proxy.challenge -}}
{{- if not (or $cfg.proxy.enabled $cfg.copilotProxy.enabled) }}{{ fail "proxy.challenge requires an enabled proxy listener" }}{{ end -}}
{{- if or (has 3129 $ports) (has 3130 $ports) }}{{ fail "proxy.challenge requires free loopback ports 3129 and 3130" }}{{ end -}}
{{- $ports = concat $ports (list 3129 3130) -}}
{{- end -}}
{{- if and $cfg.copilotProxy.enabled $cfg.proxy.enabled (has (int $cfg.proxy.port) (list 3128 3129)) }}{{ fail "the HTTPS proxy backend port conflicts with a shared proxy listener" }}{{ end -}}
{{- range $port := list $cfg.apiPort $cfg.proxy.port -}}
{{- if or (not (regexMatch `^[1-9][0-9]*$` (toJson $port))) (gt (int $port) 65535) (has (int $port) $ports) }}{{ fail "aiGateway ports must be distinct, nonreserved TCP ports" }}{{ end -}}
{{- $ports = append $ports (int $port) -}}
{{- end -}}
{{- $ids := dict -}}{{- $hosts := dict -}}{{- $destinations := dict -}}{{- $prefixes := list -}}
{{- $roles := include "infra-agentgateway.effectiveRoles" . | fromYamlArray -}}
{{- $selfHosted := $cfg.selfHosted -}}
{{- $chatFound := false -}}
{{- if not $selfHosted.enabled -}}
{{- if or $selfHosted.transcription.enabled $selfHosted.document.enabled $selfHosted.runtimes }}{{ fail "native destinations require aiGateway.selfHosted.enabled" }}{{ end -}}
{{- else -}}
{{- if not $.Values.externalGateway.enabled }}{{ fail "the self-hosted API requires externalGateway.enabled" }}{{ end -}}
{{- $_ := set $ids "self-hosted" true -}}
{{- $prefixes = append $prefixes "/local/api" -}}
{{- range include "infra-agentgateway.selfHostedNativeBindings" . | fromJsonArray -}}
{{- $_ := set $ids .id true -}}
{{- $_ := set $ids (.owner | default .id) true -}}
{{- $_ := set $destinations .destination true -}}
{{- range .requiredPermissions -}}
{{- if not (has . $roles) }}{{ fail (printf "native destination requires declared AgentGateway role %s" .) }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $profiles := .Files.Get "catalog/ai-profiles.yaml" | fromYaml -}}
{{- $upstreams := dict -}}
{{- $copilotHosts := dict -}}
{{- $catalog := dict -}}
{{- range include "infra-agentgateway.effectiveModels" . | fromYamlArray }}{{ $_ := set $catalog .name . }}{{ end -}}
{{- range $entry := $entries -}}
{{- if not (kindIs "map" $entry) }}{{ fail "aiGateway bindings must be maps" }}{{ end -}}
{{- range $key, $_ := $entry -}}
{{- if not (has $key (list "id" "enabled" "displayName" "providerId" "provider" "upstreamURL" "credentialSources" "authSecret" "routes" "billingMode" "profiles" "websocket" "models" "catalogModels" "localReroute" "normalizeStreamCreated" "attachments" "group")) }}{{ fail (printf "unsupported provider field %s" $key) }}{{ end -}}
{{- end -}}
{{- if not (kindIs "bool" $entry.enabled) }}{{ fail "aiGateway bindings require explicit boolean enabled" }}{{ end -}}
{{- if and (hasKey $entry "websocket") (not (kindIs "bool" $entry.websocket)) }}{{ fail "websocket must be boolean" }}{{ end -}}
{{- $id := $entry.id | default "" -}}
{{- if or (not (regexMatch `^[a-z0-9]([-a-z0-9]{0,30}[a-z0-9])?$` $id)) (hasKey $ids $id) }}{{ fail "aiGateway binding IDs must be unique DNS labels of at most 32 characters" }}{{ end -}}
{{- $_ := set $ids $id true -}}
{{- if $entry.enabled -}}
{{- $binding := mergeOverwrite (dict "provider" "OpenAI" "providerId" nil "displayName" $id) (deepCopy $entry) -}}
{{- $sources := $binding.credentialSources -}}
{{- if or (not (kindIs "slice" $sources)) (empty $sources) (gt (len $sources) 2) (ne (len $sources) (len (uniq $sources))) }}{{ fail "binding credentialSources must be a nonempty unique list" }}{{ end -}}
{{- range $source := $sources -}}
{{- if not (has $source (list "global" "override" "none")) }}{{ fail "binding credentialSources accepts only global, override or none" }}{{ end -}}
{{- end -}}
{{- $routes := $binding.routes -}}
{{- if not (kindIs "map" $routes) }}{{ fail "providers require routes.api and routes.inspected" }}{{ end -}}
{{- range $key, $_ := $routes }}{{ if not (has $key (list "api" "inspected" "copilot")) }}{{ fail "unknown provider route" }}{{ end }}{{ end -}}
{{- range $kind := list "api" "inspected" -}}
{{- $route := get $routes $kind -}}
{{- if not (kindIs "map" $route) }}{{ fail "providers require routes.api and routes.inspected" }}{{ end -}}
{{- range $key, $_ := $route }}{{ if not (has $key (ternary (list "enabled" "path") (list "enabled") (eq $kind "api"))) }}{{ fail "unknown provider route field" }}{{ end }}{{ end -}}
{{- if not (kindIs "bool" $route.enabled) }}{{ fail "route enabled must be boolean" }}{{ end -}}
{{- end -}}
{{- $_ := set $binding "api" $routes.api.enabled -}}
{{- $_ := set $binding "inspect" $routes.inspected.enabled -}}
{{- $copilot := ($routes.copilot | default dict).enabled | default false -}}
{{- if or $copilot (eq $binding.provider "Copilot") (eq $binding.providerId "github-copilot") -}}
{{- if or (ne $binding.group "external-subscription-providers") (ne (toJson $sources) `["override"]`) }}{{ fail "Copilot requires an override-only external subscription binding" }}{{ end -}}
{{- if not (and $copilot $cfg.copilotProxy.enabled (eq $binding.provider "Copilot") (eq $binding.providerId "github-copilot") (not $binding.api) (not $binding.inspect) (not $binding.authSecret)) }}{{ fail "Copilot requires its inspected route on the shared proxy and caller credentials" }}{{ end -}}
{{- $_ := set $binding "copilot" true -}}
{{- end -}}
{{- $_ := set $binding "subscriptionBilling" (or $copilot (eq ($binding.billingMode | default "") "included")) -}}
{{- if hasKey $routes.api "path" }}{{ $_ := set $binding "apiPath" $routes.api.path }}{{ end -}}
{{- $_ := set $binding "local" (eq (toJson $binding.credentialSources) `["none"]`) -}}
{{- if not (hasKey $binding "normalizeStreamCreated") }}{{ $_ := set $binding "normalizeStreamCreated" false }}{{ end -}}
{{- if not (kindIs "bool" $binding.normalizeStreamCreated) }}{{ fail "normalizeStreamCreated must be boolean" }}{{ end -}}
{{- if and $binding.normalizeStreamCreated (or (not $binding.local) (not (has "openai-chat-completions-v1" $binding.profiles))) }}{{ fail "normalizeStreamCreated requires a self-hosted Chat backend" }}{{ end -}}
{{- if or (not (kindIs "string" $binding.displayName)) (empty $binding.displayName) (gt (len $binding.displayName) 128) }}{{ fail "provider displayName must be a nonempty string of at most 128 characters" }}{{ end -}}
{{- $_ := set $binding "discovery" $binding.api -}}
{{- range $flag := list "api" "inspect" "local" -}}
{{- if not (kindIs "bool" (get $binding $flag)) }}{{ fail "binding api/inspect/local must be booleans" }}{{ end -}}
{{- end -}}
{{- if not (or $binding.api $binding.inspect $copilot) }}{{ fail "a binding needs an API or inspection entry" }}{{ end -}}
{{- if and $binding.api (not $.Values.externalGateway.enabled) }}{{ fail "API bindings require externalGateway.enabled for their advertised HTTPS URLs" }}{{ end -}}
{{- if and (eq $binding.provider "Custom") (not $binding.local) }}{{ fail "Custom bindings are reserved for explicit credential-free self-hosted models" }}{{ end -}}
{{- if and $binding.local (ne $binding.group "self-hosted-api-providers") }}{{ fail "credential-free providers require the self-hosted group" }}{{ end -}}
{{- if and (eq $binding.provider "Gemini") $binding.api }}{{ fail "Gemini API mounts require separate /bindings/<id>/v1beta acceptance; use api:false with inspected native Google paths" }}{{ end -}}
{{- if or (and $binding.local (ne (toJson $sources) `["none"]`)) (and (not $binding.local) (has "none" $sources)) }}{{ fail "credential-free bindings require an explicit self-hosted target with only credentialSources: [none]" }}{{ end -}}
{{- if and (not $binding.local) (empty $binding.providerId) }}{{ fail "credential-bearing bindings require providerId" }}{{ end -}}
{{- if and $binding.providerId (not (regexMatch `^[a-z0-9][a-z0-9-]{0,47}$` $binding.providerId)) }}{{ fail "binding providerId must be a lowercase provider identifier" }}{{ end -}}
{{- if has "global" $sources -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` ($binding.authSecret | default "")) }}{{ fail "global bindings require an authSecret name" }}{{ end -}}
{{- if not (has (printf "provider:%s:global-use" $binding.providerId) $roles) }}{{ fail "global binding requires its provider global-use role" }}{{ end -}}
{{- else if hasKey $binding "authSecret" -}}{{ fail "authSecret requires global in credentialSources" }}{{ end -}}
{{- $url := $binding.upstreamURL | default "" -}}
{{- $parsed := include "infra-agentgateway.validateBindingUpstream" (dict "url" $url "local" $binding.local "field" "binding") | fromJson -}}
{{- $host := first (splitList ":" $parsed.host) -}}
{{- if and $copilot (not (and (has $host $cfg.copilotProxy.inferenceHosts) (eq $url (printf "https://%s" $host)))) }}{{ fail "Copilot requires the exact selected HTTPS origin" }}{{ end -}}
{{- if and (not $binding.local) (ne $parsed.scheme "https") }}{{ fail "provider credentials require verified upstream HTTPS" }}{{ end -}}
{{- $authority := $parsed.host -}}
{{- if or (and (eq $parsed.scheme "https") (hasSuffix ":443" $authority)) (and (eq $parsed.scheme "http") (hasSuffix ":80" $authority)) }}{{ $authority = $host }}{{ end -}}
{{- $upstreamIdentity := toJson (list $binding.providerId $binding.provider (printf "%s://%s%s" $parsed.scheme $authority (trimSuffix "/" $parsed.path))) -}}
{{- if hasKey $upstreams $upstreamIdentity }}{{ fail "one provider/upstream binding must own all its credential modes and models" }}{{ end -}}
{{- $_ := set $upstreams $upstreamIdentity true -}}
{{- if $binding.inspect -}}
{{- if and $cfg.publicPassthrough.enabled (has $host $cfg.publicPassthrough.blockedHosts) }}{{ fail "blockedHosts conflicts with an inspected provider" }}{{ end -}}
{{- if and $cfg.copilotProxy.enabled (or (has $host $copilotProvider.inspectionHosts) (eq $host $copilotProvider.signInHost)) }}{{ fail "two inspection listeners cannot own the same host" }}{{ end -}}
{{- if not (or $cfg.proxy.enabled (and $cfg.proxy.challenge $cfg.copilotProxy.enabled)) }}{{ fail "inspection bindings require aiGateway.proxy.enabled or a challenged private listener" }}{{ end -}}
{{- if and $cfg.proxy.challenge (or (not (has "override" $sources)) (has $host (list $cfg.proxy.hostname $cfg.copilotProxy.hostname $.Values.infraAgentgatewayWrapper.hostname))) }}{{ fail "proxy.challenge requires an independent inspected host with caller credentials" }}{{ end -}}
{{- if and $cfg.proxy.challenge (or (gt (len $host) 253) (not (regexMatch `^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$` $host))) }}{{ fail "proxy.challenge requires an exact DNS hostname" }}{{ end -}}
{{- if or (ne $parsed.scheme "https") (not (has $parsed.host (list $host (printf "%s:443" $host)))) }}{{ fail "inspection requires an exact HTTPS upstream on port 443" }}{{ end -}}
{{- if hasKey $hosts $host }}{{ fail "only one inspected binding may own each exact hostname" }}{{ end -}}
{{- $_ := set $hosts $host true -}}
{{- end -}}
{{- if or (not (kindIs "slice" $binding.profiles)) (empty $binding.profiles) (gt (len $binding.profiles) (ternary 3 2 $copilot)) (ne (len $binding.profiles) (len (uniq $binding.profiles))) }}{{ fail "binding profiles must select unique implemented profiles" }}{{ end -}}
{{- if or (eq $host $copilotProvider.inline.host) (has "github-copilot-inline-v1" $binding.profiles) -}}
{{- if not (and $copilot $cfg.proxy.challenge (eq $host $copilotProvider.inline.host) (deepEqual $binding.profiles (list "github-copilot-inline-v1")) (not $binding.websocket)) -}}
{{- fail "Copilot inline requires its dedicated HTTPS origin, inline profile and challenged proxy" -}}
{{- end -}}
{{- $_ := set $binding "inline" true -}}
{{- end -}}
{{- range $profile := $binding.profiles -}}
{{- if or (not (hasKey $profiles $profile)) (not (has $binding.provider ((get $profiles $profile).providers | default list))) }}{{ fail "binding profile/provider combination has no admitted native path mapping" }}{{ end -}}
{{- $header := (get $profiles $profile).credentialHeader -}}
{{- if and (hasKey $binding "credentialHeader") (ne $binding.credentialHeader $header) }}{{ fail (printf "binding %s profiles require different provider credential headers" $id) }}{{ end -}}
{{- $_ := set $binding "credentialHeader" $header -}}
{{- end -}}
{{- if has "openai-codex-responses-v1" $binding.profiles -}}
{{- if ne $binding.group "external-subscription-providers" }}{{ fail "Codex requires external-subscription-providers" }}{{ end -}}
{{- if or (ne (len $binding.profiles) 1) (ne (toJson $sources) `["override"]`) }}{{ fail "Codex bindings require only openai-codex-responses-v1 and credentialSources: [override]" }}{{ end -}}
{{- if ne $url "https://chatgpt.com/backend-api/codex" }}{{ fail "Codex bindings require upstreamURL: https://chatgpt.com/backend-api/codex" }}{{ end -}}
{{- end -}}
{{- if and (eq $binding.group "external-subscription-providers") (not $copilot) (not (has "openai-codex-responses-v1" $binding.profiles)) }}{{ fail "subscription providers require an admitted subscription profile" }}{{ end -}}
{{- if hasKey $binding "billingMode" -}}
{{- if or (ne (toJson $binding.billingMode) `"included"`) (ne $binding.group "external-subscription-providers") }}{{ fail "binding billingMode accepts only included on an admitted subscription binding" }}{{ end -}}
{{- end -}}
{{- $selectedModels := $binding.models | default list -}}
{{- $aggregateChat := and $selfHosted.enabled (eq $binding.id $selfHosted.chatBindingId) -}}
{{- range $id := $binding.catalogModels | default list -}}
{{- if not (hasKey $catalog $id) }}{{ fail (printf "binding selects unknown catalog model %s" $id) }}{{ end -}}
{{- $row := get $catalog $id -}}
{{- if not $binding.local -}}
{{- if or (ne $row.provider $binding.provider) (ne (trimSuffix "/" $row.baseURL) (trimSuffix "/" $binding.upstreamURL)) (ne ($row.authSecret | default "") ($binding.authSecret | default "")) }}{{ fail "catalog model provider, upstream and global credential must match its binding" }}{{ end -}}
{{- else if ne (toJson $row.local) "true" }}{{ fail "self-hosted bindings require catalog models with local:true" }}{{ end -}}
{{- $model := dict "name" $id "upstreamModel" $row.model "displayName" ($row.label | default $id) "piiMode" (include "infra-agentgateway.piiMode" $row) "contentTracingEnabled" ($row.contentTracingEnabled | default false) "attachments" ($row.attachments | default ($binding.attachments | default dict)) -}}
{{- if hasKey $row "credentialSources" }}{{ $_ := set $model "credentialSources" $row.credentialSources }}{{ end -}}
{{- if hasKey $row "supportsImages" }}{{ $_ := set $model "supportsImages" $row.supportsImages }}{{ end -}}
{{- $selectedModels = append $selectedModels $model -}}
{{- end -}}
{{- if or (not (kindIs "slice" $selectedModels)) (empty $selectedModels) (gt (len $selectedModels) 100) }}{{ fail "binding models must select 1-100 canonical models" }}{{ end -}}
{{- $models := list -}}{{- $aliases := dict -}}{{- $modelBindings := dict -}}
{{- $subscription := include "infra-agentgateway.copilotSubscription" $ -}}
{{- range $model := $selectedModels -}}
{{- range $key, $_ := $model -}}
{{- $fields := list "name" "upstreamModel" "displayName" "piiMode" "contentTracingEnabled" "attachments" "supportsImages" "credentialSources" -}}
{{- if $copilot }}{{ $fields = append $fields "profiles" }}{{ end -}}
{{- if $aggregateChat }}{{ $fields = concat $fields (list "upstreamURL" "runtimeSecretRef" "normalizeStreamCreated") }}{{ end -}}
{{- if not (has $key $fields) }}{{ fail (printf "unsupported binding model field %s" $key) }}{{ end -}}
{{- end -}}
{{- $name := $model.name | default "" -}}{{- $upstream := $model.upstreamModel | default "" -}}
{{- $dynamic := eq $name $subscription -}}
{{- if $dynamic -}}
{{- if or (not $copilot) (hasKey $model "upstreamModel") (hasKey $model "profiles") $model.contentTracingEnabled (ne (include "infra-agentgateway.piiMode" $model) "enforce") }}{{ fail "Copilot subscription requires enforced PII, no tracing and no fixed upstreamModel or profile overrides" }}{{ end -}}
{{- $upstream = $name -}}
{{- $_ := set $binding "subscription" $name -}}
{{- end -}}
{{- if not (regexMatch `^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$` $name) }}{{ fail "binding model name must be a canonical permission-safe ID" }}{{ end -}}
{{- if not (regexMatch `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$` $upstream) }}{{ fail "binding upstreamModel must be an exact provider model ID" }}{{ end -}}
{{- if hasKey $modelBindings $name }}{{ fail "duplicate canonical model in binding" }}{{ end -}}
{{- range $alias := list $name $upstream | uniq -}}
{{- if hasKey $aliases $alias }}{{ fail "canonical and upstream model aliases must not collide" }}{{ end -}}
{{- $_ := set $aliases $alias true -}}
{{- end -}}
{{- if hasKey $destinations $name }}{{ fail "each canonical model must belong to exactly one provider/upstream binding" }}{{ end -}}
{{- $_ := set $destinations $name true -}}
{{- $normalized := mergeOverwrite (dict "contentTracingEnabled" false "attachments" (deepCopy ($binding.attachments | default dict)) "displayName" $name) (deepCopy $model) -}}
{{- $_ := set $normalized "piiMode" (include "infra-agentgateway.piiMode" $model) -}}
{{- if $binding.inline -}}
{{- if or $binding.attachments $normalized.attachments $normalized.supportsImages }}{{ fail "Copilot inline is text-only" }}{{ end -}}
{{- if not (and (eq (len $selectedModels) 1) (eq $upstream $copilotProvider.inline.engine) (eq $name (printf "remote/github/copilot/%s" $upstream)) (eq $normalized.piiMode "enforce") (not $normalized.contentTracingEnabled)) -}}
{{- fail "Copilot inline requires one approved fixed engine with enforced inspection and no tracing" -}}
{{- end -}}
{{- else if and $copilot (or (has (trimPrefix "remote/github/copilot/" $name) $copilotProvider.suggestionModels) (has $upstream $copilotProvider.suggestionModels)) -}}
{{- fail "Copilot suggestion models require their own binding" -}}
{{- end -}}
{{- if and $copilot (not $dynamic) -}}
{{- if or (eq $normalized.piiMode "disabled") (not (regexMatch `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` $upstream)) }}{{ fail "Copilot Chat requires PII inspection and an exact wire model ID" }}{{ end -}}
{{- $supported := without $binding.profiles "github-copilot-messages-v1" -}}
{{- if hasKey $model "profiles" -}}
{{- if or (not (kindIs "slice" $model.profiles)) (empty $model.profiles) (not (deepEqual $model.profiles (uniq $model.profiles))) }}{{ fail "Copilot model profiles must be a nonempty unique list" }}{{ end -}}
{{- range $model.profiles }}{{ if not (has . $supported) }}{{ fail "unsupported fixed Copilot model profile" }}{{ end }}{{ end -}}
{{- else -}}
{{- if not $supported }}{{ fail "fixed Copilot models need a Chat or Responses profile" }}{{ end -}}
{{- $_ := set $normalized "profiles" $supported -}}
{{- end -}}
{{- end -}}
{{- if and $copilot $normalized.contentTracingEnabled (not (deepEqual $binding.profiles (list "github-copilot-chat-v1"))) }}{{ fail "Copilot content tracing requires a Chat-only binding" }}{{ end -}}
{{- $streamFix := $binding.normalizeStreamCreated -}}
{{- if hasKey $model "normalizeStreamCreated" -}}
{{- if not (kindIs "bool" $model.normalizeStreamCreated) }}{{ fail "model normalizeStreamCreated must be boolean" }}{{ end -}}
{{- $streamFix = $model.normalizeStreamCreated -}}
{{- end -}}
{{- if hasKey $model "upstreamURL" -}}
{{- $_ := include "infra-agentgateway.validateBindingUpstream" (dict "url" $model.upstreamURL "local" $binding.local "privateHttp" true "field" "chat model") -}}
{{- end -}}
{{- if hasKey $model "runtimeSecretRef" -}}
{{- $ref := $model.runtimeSecretRef -}}
{{- if or (not (kindIs "map" $ref)) (ne (len $ref) 2) (not (regexMatch `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` ($ref.name | default ""))) (not (regexMatch `^[A-Za-z0-9._-]+$` ($ref.key | default ""))) (not (hasPrefix "https://" ($model.upstreamURL | default $url))) }}{{ fail "chat model runtimeSecretRef requires exactly name and key and verified HTTPS" }}{{ end -}}
{{- end -}}
{{- if hasKey $model "credentialSources" -}}
{{- $allowed := $model.credentialSources -}}
{{- if or (not (kindIs "slice" $allowed)) (empty $allowed) (gt (len $allowed) 2) (ne (len $allowed) (len (uniq $allowed))) }}{{ fail "model credentialSources must be a nonempty unique list" }}{{ end -}}
{{- range $source := $allowed -}}
{{- if not (has $source $sources) }}{{ fail "model credentialSources must be a subset of binding credentialSources" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- if or (not (kindIs "string" $normalized.displayName)) (empty $normalized.displayName) (gt (len $normalized.displayName) 128) }}{{ fail "binding model displayName must be a nonempty string of at most 128 characters" }}{{ end -}}
{{- if not (kindIs "bool" $normalized.contentTracingEnabled) }}{{ fail "binding model tracing flag must be boolean" }}{{ end -}}
{{- $permissions := list "llm:invoke" (printf "model:%s:invoke" $name) -}}
{{- range $permission := $permissions -}}
{{- if not (has $permission $roles) }}{{ fail (printf "binding requires declared AgentGateway role %s" $permission) }}{{ end -}}
{{- end -}}
{{- $_ := set $normalized "model" $upstream -}}{{- $_ := set $normalized "local" $binding.local -}}
{{- $models = append $models $normalized -}}
{{- $_ := set $modelBindings $name (dict "upstream_model" $upstream "required_permissions" $permissions "content_tracing_enabled" $normalized.contentTracingEnabled "normalize_stream_created" $streamFix) -}}
{{- if and $copilot (hasKey $model "profiles") -}}
{{- $_ := set (get $modelBindings $name) "allowed_profiles" $model.profiles -}}
{{- end -}}
{{- end -}}
{{- if $copilot -}}
{{- $origins := list $host -}}
{{- if $binding.subscription -}}
{{- $approved := $copilotProvider.subscriptionHosts -}}
{{- if not (has $host $approved) }}{{ fail "unsupported Copilot subscription origin" }}{{ end -}}
{{- range $cfg.copilotProxy.inferenceHosts }}{{ if has . $approved }}{{ $origins = append $origins . }}{{ end }}{{ end -}}
{{- else if has "github-copilot-messages-v1" $binding.profiles }}{{ fail "Copilot Messages requires the subscription destination" }}{{ end -}}
{{- $_ := set $binding "origins" (uniq $origins) -}}
{{- range $binding.origins -}}
{{- if hasKey $copilotHosts . }}{{ fail "one Copilot binding must own all models on each origin" }}{{ end -}}
{{- $_ := set $copilotHosts . true -}}
{{- end -}}
{{- end -}}
{{- $context := deepCopy $ -}}
{{- $_ := set $context.Values.openrouterCatalog "enabled" false -}}
{{- $_ := set $context.Values.guardrails.llmPolicyEngine "models" $models -}}
{{- $_ := set $context.Values.guardrails.llmPolicyEngine "attachmentPolicyVersion" "4.1" -}}
{{- $_ := set $context.Values.guardrails.llmPolicyEngine "localTarget" (dict) -}}
{{- $_ := set $context.Values.infraAgentgatewayWrapper "llamacpp" (dict "enabled" $binding.local "host" $host) -}}
{{- $attachment := include "infra-agentgateway.attachmentPolicy" $context | fromJson -}}
{{- $_ := unset $attachment "image_reroutes" -}}
{{- $_ := set $binding "models" $models -}}{{- $_ := set $binding "modelBindings" $modelBindings -}}
{{- $_ := set $binding "attachmentPolicy" $attachment -}}{{- $_ := set $binding "host" $host -}}
{{- $prefix := printf "/bindings/%s" $id -}}
{{- if hasKey $binding "apiPath" -}}
{{- if or (not (kindIs "string" $binding.apiPath)) (not (regexMatch `^(/[a-z0-9][a-z0-9-]*)+$` $binding.apiPath)) (gt (len $binding.apiPath) 128) (hasSuffix "/v1" $binding.apiPath) (hasPrefix "/bindings" $binding.apiPath) }}{{ fail "binding apiPath must be a bounded absolute lowercase path without /v1, trailing slash or reserved /bindings prefix" }}{{ end -}}
{{- if or (eq $binding.apiPath "/override") (hasPrefix "/override/" $binding.apiPath) (eq $binding.apiPath "/mcp") (hasPrefix "/mcp/" $binding.apiPath) }}{{ fail "binding API paths cannot use reserved /override or /mcp prefixes" }}{{ end -}}
{{- $prefix = $binding.apiPath -}}
{{- end -}}
{{- if $aggregateChat -}}
{{- if not (and $binding.api $binding.local (eq (toJson $binding.profiles) `["openai-chat-completions-v1"]`)) }}{{ fail "selfHosted.chatBindingId must select an enabled self-hosted Chat-only API binding" }}{{ end -}}
{{- if and (hasKey $binding "apiPath") (ne $prefix "/self-hosted/api") }}{{ fail "the selected self-hosted Chat binding must set routes.api.path to /self-hosted/api or omit it" }}{{ end -}}
{{- $prefix = "/self-hosted/api" -}}
{{- $_ := set $binding "discovery" false -}}
{{- $_ := set $binding "aggregateChat" true -}}
{{- $chatFound = true -}}
{{- end -}}
{{- if $binding.api -}}
{{- range $existing := $prefixes -}}
{{- if or (eq $prefix $existing) (hasPrefix (printf "%s/" $existing) $prefix) (hasPrefix (printf "%s/" $prefix) $existing) }}{{ fail "binding API paths must not overlap" }}{{ end -}}
{{- end -}}
{{- $prefixes = append $prefixes $prefix -}}
{{- end -}}
{{- $_ := set $binding "prefix" $prefix -}}
{{- $operations := list -}}
{{- $apiMatches := dict -}}
{{- $inspectedMatches := dict -}}
{{- range $profileId := $binding.profiles -}}
{{- $profile := get $profiles $profileId -}}
{{- range $operation := $profile.operations -}}
{{- $paths := list -}}
{{- if eq $profileId "google-generate-content-v1" -}}
{{- range $alias := keys $aliases | sortAlpha -}}
{{- $paths = append $paths (printf "/v1beta/models/%s:%s" $alias $operation.id) -}}
{{- end -}}
{{- else if $binding.inline -}}
{{- $paths = list (replace "{model}" $copilotProvider.inline.engine $profile.path) -}}
{{- else -}}
{{- $paths = list $profile.path -}}
{{- end -}}
{{- $proxyPaths := ternary (list ($profile.proxyPath | default "")) $paths (hasKey $profile "proxyPath") -}}
{{/* Model routes match POST. API prefixes are disjoint; inspection matches the native path. */}}
{{- if $binding.api -}}
{{- range $path := $paths -}}
{{- if hasKey $apiMatches $path }}{{ fail (printf "binding %s has overlapping API POST matches on %s" $id $path) }}{{ end -}}
{{- $_ := set $apiMatches $path true -}}
{{- end -}}
{{- end -}}
{{- if or $binding.inspect $copilot -}}
{{- range $path := $proxyPaths -}}
{{- if hasKey $inspectedMatches $path }}{{ fail (printf "binding %s has overlapping inspected POST matches on %s" $id $path) }}{{ end -}}
{{- $_ := set $inspectedMatches $path true -}}
{{- end -}}
{{- end -}}
{{- $operations = append $operations (dict "profile" $profileId "id" $operation.id "paths" $paths "proxyPaths" $proxyPaths) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $binding "operations" $operations -}}
{{- if gt (len $operations) 16 }}{{ fail "model operations exceed 16 native conditional branches" }}{{ end -}}
{{- if has "global" $sources -}}
{{- $_ := set $binding "configuredCredentialSources" $sources -}}
{{- $credential := include "infra-agentgateway.globalCredential" (dict "root" $ "name" $binding.authSecret) | fromJson -}}
{{- if not $credential.available }}{{ $_ := set $binding "credentialSources" (without $sources "global") }}{{ end -}}
{{- end -}}
{{- range $model := $binding.models -}}
{{- $allowed := $model.credentialSources | default $sources -}}
{{- if and $binding.inspect (not $binding.api) (not (has "override" $allowed)) }}{{ fail "inspected-only models require override credentials" }}{{ end -}}
{{- $_ := set $model "configuredCredentialSources" $allowed -}}
{{- $effectiveModes := list -}}
{{- range $source := $binding.credentialSources -}}
{{- if has $source $allowed }}{{ $effectiveModes = append $effectiveModes $source }}{{ end -}}
{{- end -}}
{{- $_ := set $model "credentialSources" $effectiveModes -}}
{{- end -}}
{{- $apiEntries := list -}}
{{- if $binding.api -}}
{{- range $source := $sources -}}
{{- $override := and (eq $source "override") (not (has "openai-codex-responses-v1" $binding.profiles)) -}}
{{- $name := ternary "api-override" "api" $override -}}
{{- $entryPrefix := ternary (printf "/override%s" $prefix) $prefix $override -}}
{{- $entry := dict "name" $name "id" (printf "api-%s%s" $id (ternary "-override" "" $override)) "mode" "api" "listener" "api-bindings" "prefix" $entryPrefix "source" $source "identityHeader" (ternary "authorization-neurwerk" "authorization" (eq $source "override")) -}}
{{- $apiEntries = append $apiEntries $entry -}}
{{- end -}}
{{- end -}}
{{- $_ := set $binding "apiEntries" $apiEntries -}}
{{- if $binding.websocket -}}
{{- $ws := include "infra-agentgateway.websocketEntries" (dict "root" $ "binding" $binding "profiles" $profiles) | fromJsonArray -}}
{{- if $ws -}}
{{- if or (has 8083 $ports) (eq (int $.Values.guardrails.llmPolicyEngine.extProcPort) 9001) }}{{ fail "websocket requires free gateway port 8083 and extProc port 9001" }}{{ end -}}
{{- $_ := set $binding "wsEntries" $ws -}}
{{- end -}}
{{- end -}}
{{- $effective = append $effective $binding -}}
{{- end -}}
{{- end -}}
{{- if and (has $copilotProvider.inline.host $copilotProvider.inspectionHosts) (not (hasKey $copilotHosts $copilotProvider.inline.host)) }}{{ fail "selected Copilot inline origin requires an enabled binding" }}{{ end -}}
{{- if and $selfHosted.enabled (not $chatFound) }}{{ fail "selfHosted.chatBindingId must select an enabled self-hosted Chat API binding" }}{{ end -}}
{{- if gt (len $hosts) 62 }}{{ fail "inspection supports at most 62 providers: Gateway API allows 64 listeners, including API and forward-proxy" }}{{ end -}}
{{- if and $cfg.proxy.challenge (empty $hosts) (empty $copilotProvider.inspectionHosts) }}{{ fail "proxy.challenge requires an inspected destination" }}{{ end -}}
{{- $standaloneCount := add 2 (len $hosts) (ternary 1 0 $cfg.proxy.challenge) (ternary 1 0 (not (empty (include "infra-agentgateway.websocketEnabled" $effective)))) -}}
{{- if and (not $cfg.copilotProxy.enabled) (gt $standaloneCount 64) -}}
{{- fail "inspection, tunnel and websocket exceed the Gateway limit of 64 listeners" -}}
{{- end -}}
{{- if and $cfg.copilotProxy.enabled (gt (add 2 (len $copilotProvider.inspectionHosts) (len $hosts) (ternary 1 0 $cfg.publicPassthrough.enabled) (ternary 1 0 $cfg.proxy.enabled)) 64) }}{{ fail "shared proxy exceeds the Gateway limit of 64 listeners" }}{{ end -}}
{{- if gt (len $destinations) 256 }}{{ fail "aggregate model destinations exceed 256" }}{{ end -}}
{{- $localTargets := dict -}}
{{- range $binding := $effective -}}
{{- if $binding.local -}}
{{- range $model := $binding.models -}}
{{- $settings := get $binding.modelBindings $model.name -}}
{{- $_ := set $localTargets $model.name (dict "binding_id" $binding.id "upstream_model" $model.upstreamModel "required_permissions" $settings.required_permissions "content_tracing_enabled" $model.contentTracingEnabled "normalize_stream_created" $settings.normalize_stream_created "upstreamURL" ($model.upstreamURL | default $binding.upstreamURL) "runtimeSecretRef" ($model.runtimeSecretRef | default dict) "provider" $binding.provider) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $binding := $effective -}}
{{- $targets := dict -}}
{{- if $binding.localReroute -}}
{{- if or $binding.local (not (has "global" ($binding.configuredCredentialSources | default $binding.credentialSources))) (not (hasKey $localTargets $binding.localReroute)) }}{{ fail "localReroute requires a global binding and an explicitly selected self-hosted target" }}{{ end -}}
{{- $target := deepCopy (get $localTargets $binding.localReroute) -}}
{{- $_ := set $binding "localRerouteBackend" (deepCopy $target) -}}
{{- $_ := unset $target "upstreamURL" -}}{{- $_ := unset $target "provider" -}}
{{- $_ := unset $target "runtimeSecretRef" -}}
{{- $_ := set $targets $binding.localReroute $target -}}
{{- range $name, $model := $binding.modelBindings }}{{ $_ := set $model "allowed_reroutes" (list $binding.localReroute) }}{{ end -}}
{{- end -}}
{{- $_ := set $binding "rerouteTargets" $targets -}}
{{- end -}}
{{- if not (kindIs "bool" $cfg.proxy.enabled) }}{{ fail "aiGateway.proxy.enabled must be boolean" }}{{ end -}}
{{- range $field, $_ := $cfg.proxy -}}
{{- if not (has $field (list "enabled" "challenge" "hostname" "port" "publicPort" "tlsSecretName" "signerSecretName" "ingressPeers")) }}{{ fail (printf "unknown aiGateway.proxy field %s" $field) }}{{ end -}}
{{- end -}}
{{- if $cfg.proxy.enabled -}}
{{- range $field := list "hostname" "tlsSecretName" "signerSecretName" -}}
{{- if not (regexMatch `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` (get $cfg.proxy $field)) }}{{ fail (printf "aiGateway.proxy.%s must be an exact DNS name" $field) }}{{ end -}}
{{- end -}}
{{- if or (not (regexMatch `^[1-9][0-9]*$` (toJson $cfg.proxy.publicPort))) (gt (int $cfg.proxy.publicPort) 65535) }}{{ fail "aiGateway.proxy.publicPort must be a TCP port" }}{{ end -}}
{{- if eq $cfg.proxy.hostname $.Values.infraAgentgatewayWrapper.hostname }}{{ fail "API and proxy hostnames must differ for shared HTTPS ingress" }}{{ end -}}
{{- if or (eq $cfg.proxy.tlsSecretName "infra-agentgateway-tls") (eq $cfg.proxy.tlsSecretName $cfg.proxy.signerSecretName) }}{{ fail "proxy TLS must use its own Secret, separate from API TLS and inspection signing" }}{{ end -}}
{{- if and (empty $hosts) (not $cfg.copilotProxy.enabled) }}{{ fail "proxy requires at least one inspected binding" }}{{ end -}}
{{- if or (not (kindIs "slice" $cfg.proxy.ingressPeers)) (empty $cfg.proxy.ingressPeers) }}{{ fail "proxy requires explicit ingressPeers for the selected L4 path" }}{{ end -}}
{{- range $peer := $cfg.proxy.ingressPeers -}}
{{- if or (empty (($peer.namespaceSelector | default dict).matchLabels)) (empty (($peer.podSelector | default dict).matchLabels)) (hasKey $peer "ipBlock") }}{{ fail "proxy ingressPeers require explicit namespace and pod labels" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $effective | toJson -}}
{{- end -}}

{{- define "infra-agentgateway.aiRevision" -}}
{{- if not (hasKey . "_gatewayRevision") -}}
{{- $revision := dict "endpointAuthVersion" 1 "identityTelemetryVersion" 2 "admissionVersion" 6 "catalogVersion" 3 "bindings" (include "infra-agentgateway.aiBindings" . | fromJsonArray) "approvedOidcClients" .Values.aiGateway.approvedOidcClients "profiles" (.Files.Get "catalog/ai-profiles.yaml" | fromYaml) "models" (include "infra-agentgateway.effectiveModels" . | fromYamlArray) "mcp" (include "infra-agentgateway.effectiveMcpServers" . | fromYamlArray) -}}
{{- if .Values.aiGateway.selfHosted.enabled }}{{ $_ := set $revision "native" (include "infra-agentgateway.selfHostedNativeBindings" . | fromJsonArray) }}{{ end -}}
{{- $provider := include "infra-agentgateway.copilotProfile" . | fromJson -}}
{{- if $provider.inspectionHosts }}{{ $_ := set $revision "copilot" $provider }}{{ end -}}
{{- if or .Values.aiGateway.proxy.enabled .Values.aiGateway.copilotProxy.enabled }}{{ $_ := set $revision "proxyAccess" (include "infra-agentgateway.proxyAccessPolicy" . | fromJson) }}{{ end -}}
{{- if .Values.aiGateway.proxy.challenge }}{{ $_ := set $revision "tunnel" (include "infra-agentgateway.tunnelDestinations" . | fromJson) }}{{ end -}}
{{- $_ := set . "_gatewayRevision" ($revision | toJson | sha256sum) -}}
{{- end -}}
{{- get . "_gatewayRevision" -}}
{{- end -}}
