{{- define "infra-agentgateway.selfHostedNativeBindings" -}}
{{- $selfHosted := .Values.aiGateway.selfHosted -}}
{{- $bindings := list -}}
{{- if $selfHosted.transcription.enabled -}}
{{- $settings := $selfHosted.transcription -}}
{{- $_ := required "transcription requires upstreamModel" $settings.upstreamModel -}}
{{- if gt (int $settings.maxFileBytes) (int $settings.maxRequestBytes) }}{{ fail "transcription maxFileBytes cannot exceed maxRequestBytes" }}{{ end -}}
{{- $bindings = append $bindings (dict
  "id" "whisper" "label" "Whisper" "destination" "self-hosted/stt-general"
  "profile" "openai-audio-transcriptions-v1" "credentialHeader" "authorization"
  "upstreamURL" $settings.upstreamURL "upstreamModel" $settings.upstreamModel
  "runtimeSecretRef" $settings.runtimeSecretRef
  "limits" (dict "max_request_bytes" (int $settings.maxRequestBytes) "max_file_bytes" (int $settings.maxFileBytes) "max_total_file_bytes" (int $settings.maxFileBytes))
  "operations" (list (dict "id" "audio-transcriptions" "method" "POST" "path" "/audio/transcriptions" "upstreamPath" "/v1/audio/transcriptions"))) -}}
{{- end -}}
{{- if $selfHosted.document.enabled -}}
{{- if not .Values.docling.enabled }}{{ fail "native document routing requires enabled Docling" }}{{ end -}}
{{- $internal := eq .Values.docling.mode "internal" -}}
{{- $external := .Values.docling.external | default dict -}}
{{- $document := $selfHosted.document -}}
{{- $customOrigin := and (not $internal) (not (empty $document.upstreamURL)) -}}
{{- $upstreamURL := "https://docling.docling.svc.cluster.local" -}}
{{- $caConfigMap := "infra-openbao-ca-bundle" -}}
{{- if not $internal -}}
  {{- $upstreamURL = $external.url | default "" -}}
  {{- $caConfigMap = $external.caConfigMap | default "" -}}
  {{- if $customOrigin -}}
    {{- $upstreamURL = $document.upstreamURL -}}
    {{- $caConfigMap = $document.caConfigMap -}}
  {{- else if $document.caConfigMap -}}
    {{- fail "aiGateway.selfHosted.document.caConfigMap requires upstreamURL" -}}
  {{- end -}}
  {{- if not (hasPrefix "https://" $upstreamURL) }}{{ fail "native external Docling requires a verified HTTPS origin" }}{{ end -}}
{{- end -}}
{{- $attachments := .Values.documentAttachments -}}
{{- $bindings = append $bindings (dict
  "id" "docling" "label" "Docling Standard" "destination" "self-hosted/docling-standard"
  "profile" "docling-serve-v1" "credentialHeader" "x-api-key"
  "upstreamURL" $upstreamURL "rewriteHost" $customOrigin
  "address" $document.address "caConfigMap" $caConfigMap
  "fixedAddress" (not $internal) "catalogPath" "/document"
  "runtimeSecretRef" $selfHosted.document.runtimeSecretRef
  "limits" (dict "max_request_bytes" 58720256 "max_file_bytes" (min 20971520 $attachments.fileBytes)
    "max_total_file_bytes" (min 41943040 $attachments.totalBytes))
  "operations" (list
    (dict "id" "document-file" "method" "POST" "path" "/document/file" "upstreamPath" "/v1/convert/file")
    (dict "id" "document-source" "method" "POST" "path" "/document/source" "upstreamPath" "/v1/convert/source")
    (dict "id" "document-file-async" "method" "POST" "path" "/document/file/async" "upstreamPath" "/v1/convert/file/async")
    (dict "id" "document-source-async" "method" "POST" "path" "/document/source/async" "upstreamPath" "/v1/convert/source/async")
    (dict "id" "document-status" "method" "GET" "task" true "path" "/document/status" "upstreamPath" "/v1/status/poll")
    (dict "id" "document-result" "method" "GET" "task" true "path" "/document/result" "upstreamPath" "/v1/result"))) -}}
{{- end -}}
{{- range $id, $settings := $selfHosted.runtimes -}}
{{- $owner := $id -}}
{{- $label := $id -}}
{{- $operation := dict "method" "POST" -}}
{{- $profile := "" -}}
{{- $operations := list -}}
{{- $maxBytes := 1048576 -}}
{{- $runtimeSecretRef := $settings.runtimeSecretRef -}}
{{- $ownerAware := eq ($settings.sessionOwnership | default "") "gateway-principal" -}}
{{- if and (ne $id "diarization-general") (or (hasKey $settings "principalId") (hasKey $settings "sessionOwnership") (hasKey $settings "gatewayRuntimeSecretRef")) }}{{ fail "session ownership settings are reserved for diarization-general" }}{{ end -}}
{{- if and (ne $id "tts-german") (or (hasKey $settings "recipe") (hasKey $settings "upstreamModel")) }}{{ fail "recipe and upstreamModel are reserved for tts-german" }}{{ end -}}
{{- if eq $id "tts-german" -}}
{{- if not (has $settings.recipe (list "kokoro" "chatterbox")) }}{{ fail "tts-german requires recipe kokoro or chatterbox" }}{{ end -}}
{{- $label = "German text to speech" -}}
{{- $profile = "openai-audio-speech-v1" -}}
{{- $operation = merge $operation (dict "id" "audio-speech" "path" "/audio/speech" "upstreamPath" "/v1/audio/speech") -}}
{{- if eq $settings.recipe "kokoro" -}}
{{- $operations = list (dict "id" "audio-voices" "method" "GET" "path" "/audio/voices" "upstreamPath" "/v1/audio/voices" "profile" "kokoro-audio-voices-v1") -}}
{{- end -}}
{{- else if eq $id "vad-general" -}}
{{- $label = "Speech timestamps" -}}
{{- $profile = "silero-audio-timestamps-v1" -}}
{{- $maxBytes = 27262976 -}}
{{- $operation = merge $operation (dict "id" "audio-speech-timestamps" "path" "/audio/speech/timestamps" "upstreamPath" "/v1/audio/speech/timestamps") -}}
{{- else if eq $id "diarization-general" -}}
{{- $label = "Speaker diarization" -}}
{{- $profile = "nemotron-diarization-stream-v1" -}}
{{- if or $settings.principalId (not $ownerAware) -}}
{{- if not (regexMatch (include "infra-agentgateway.diarizationUUID" .) ($settings.principalId | default "")) }}{{ fail "diarization requires a valid managed service-account principal UUID when configured in owner-aware mode, or always in legacy mode" }}{{ end -}}
{{- end -}}
{{- if $ownerAware -}}
{{- if or (hasKey $settings "runtimeSecretRef") (not $settings.gatewayRuntimeSecretRef) }}{{ fail "gateway-principal diarization requires gatewayRuntimeSecretRef instead of the legacy runtimeSecretRef" }}{{ end -}}
{{- $runtimeSecretRef = $settings.gatewayRuntimeSecretRef -}}
{{- else if or (not $runtimeSecretRef) (hasKey $settings "gatewayRuntimeSecretRef") -}}
{{- fail "legacy diarization requires runtimeSecretRef and does not accept gatewayRuntimeSecretRef" -}}
{{- end -}}
{{- $operation = dict "method" "GET" "id" "audio-diarization-stream" "path" "/audio/diarization/stream" "upstreamPath" (ternary "/v1/diarization/gateway/stream" "/v1/diarization/stream" $ownerAware) "websocket" true -}}
{{- else -}}
{{- $predict := hasSuffix "-predict" $id -}}
{{- $verb := ternary "predict" "extract" $predict -}}
{{- $owner = trimSuffix (printf "-%s" $verb) $id -}}
{{- $label = $owner -}}
{{- $profile = ternary "kserve-ner-v1" "gliner-ner-v1" $predict -}}
{{- $path := printf "/models/%s:%s" $owner $verb -}}
{{- if and $predict $settings.runtimeSecretRef }}{{ fail "KServe NER does not support runtime bearer authentication" }}{{ end -}}
{{- $operation = merge $operation (dict "id" (printf "ner-%s" $verb) "path" $path "upstreamPath" (ternary (printf "/v1%s" $path) "/extract" $predict)) -}}
{{- end -}}
{{- $bindings = append $bindings (dict
  "id" $id "owner" $owner "label" $label "destination" (printf "self-hosted/%s" $owner)
  "profile" $profile "credentialHeader" "authorization" "fixedAddress" true
  "upstreamURL" $settings.upstreamURL "address" $settings.address "allowHttp" $settings.allowHttp
  "caConfigMap" $settings.caConfigMap "principalId" $settings.principalId "sessionOwnership" $settings.sessionOwnership
  "privateHttpBearerAllowed" (or $ownerAware (eq $id "ner-multilingual-extract") (and (eq $id "tts-german") (eq $settings.recipe "kokoro")))
  "upstreamModel" ($settings.upstreamModel | default (ternary "tts-german" "" (eq $id "tts-german"))) "runtimeSecretRef" $runtimeSecretRef
  "limits" (dict "max_request_bytes" $maxBytes "max_file_bytes" (min 26214400 $maxBytes) "max_total_file_bytes" (min 26214400 $maxBytes))
  "operations" (prepend $operations $operation)) -}}
{{- end -}}
{{- range $binding := $bindings -}}
{{- $url := urlParse $binding.upstreamURL -}}
{{- if not (regexMatch `^https?://[a-z0-9][a-z0-9.-]*(:[1-9][0-9]{0,4})?/?$` $binding.upstreamURL) }}{{ fail "native runtime upstreamURL must be a fixed HTTP(S) origin" }}{{ end -}}
{{- $host := first (splitList ":" $url.host) -}}
{{- if or (eq $host "localhost") (hasSuffix ".localhost" $host) (and (eq $url.scheme "http") (not (regexMatch `^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$` $host))) }}{{ fail "native runtimes require HTTPS or an explicit private HTTP IPv4 address" }}{{ end -}}
{{- if and $binding.rewriteHost (gt (len $host) 253) }}{{ fail "native Docling upstream hostname cannot exceed 253 characters" }}{{ end -}}
{{- $port := ternary 443 80 (eq $url.scheme "https") -}}
{{- if contains ":" $url.host }}{{ $port = int (last (splitList ":" $url.host)) }}{{ end -}}
{{- if gt $port 65535 }}{{ fail "native runtime port must be at most 65535" }}{{ end -}}
{{- if and (eq $binding.id "docling") $binding.fixedAddress $.Values.externalGateway.enabled (eq $url.scheme "https") -}}
{{- $gateway := $.Values.infraAgentgatewayWrapper -}}
{{- $exposedPort := int $.Values.traefik.ports.websecure.exposedPort -}}
{{- $callerPort := or (eq $port (int $gateway.ports.gateway.tls)) (eq $port $exposedPort) -}}
{{- if and $callerPort (eq (trimSuffix "." $host) (trimSuffix "." (lower $gateway.hostname))) -}}
{{- fail "native external Docling cannot use the AgentGateway caller HTTPS listener as its upstream origin" -}}
{{- end -}}
{{- end -}}
{{- if $binding.fixedAddress -}}
{{- $address := $binding.address | default "" -}}
{{- if not (regexMatch `^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)([0-9]{1,3}\.)*[0-9]{1,3}$` $address) }}{{ fail "native runtime address must be an explicit private IPv4 address" }}{{ end -}}
{{- $octets := splitList "." $address -}}
{{- if ne (len $octets) 4 }}{{ fail "native runtime address must have four octets" }}{{ end -}}
{{- range $octet := $octets -}}
{{- if or (gt (int $octet) 255) (ne (toString (int $octet)) $octet) }}{{ fail "invalid native runtime IPv4 address" }}{{ end -}}
{{- end -}}
{{- if eq $url.scheme "http" -}}
{{- if or (not $binding.allowHttp) (ne $host $address) $binding.caConfigMap }}{{ fail "native HTTP requires allowHttp and the exact private address, without CA configuration" }}{{ end -}}
{{- if and $binding.runtimeSecretRef (not $binding.privateHttpBearerAllowed) }}{{ fail "native runtime HTTP bearer is not supported for this profile" }}{{ end -}}
{{- if and (eq $binding.id "diarization-general") (ne $port 8010) }}{{ fail "private HTTP diarization requires worker port 8010" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- $_ := set $binding "host" $host -}}{{- $_ := set $binding "port" $port -}}
{{- $_ := set $binding "tls" (eq $url.scheme "https") -}}
{{- $_ := set $binding "requiredPermissions" (list "llm:invoke" (printf "model:%s:invoke" $binding.destination)) -}}
{{- end -}}
{{- $bindings | toJson -}}
{{- end -}}

{{- define "infra-agentgateway.diarizationUUID" -}}
^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$
{{- end -}}

{{- define "infra-agentgateway.diarizationCaller" -}}
{{- $managed := "false" -}}
{{- if .settings.principalId -}}
{{- $managed = printf `(%s.credential_kind == "managed" && %s.principal_id == %q)` .identity .identity .settings.principalId -}}
{{- end -}}
{{- if eq (.settings.sessionOwnership | default "") "gateway-principal" -}}
{{- $uuid := include "infra-agentgateway.diarizationUUID" . | toJson -}}
((has(jwt.sub) && jwt.sub.matches({{ $uuid }}) && has(jwt.sid) && type(jwt.sid) == string &&
  (jwt.sid.matches({{ $uuid }}) || jwt.sid.matches("^[A-Za-z0-9_-]{24}$")) &&
  !has(jwt.client_id) && !has(jwt.clientId) &&
  (!has(jwt.preferred_username) || !jwt.preferred_username.startsWith("service-account-"))) ||
 (!has(jwt.sub) && {{ .identity }}.principal_id.matches({{ $uuid }}) &&
  ({{ .identity }}.credential_kind == "personal" || {{ $managed }})))
{{- else -}}
(!has(jwt.sub) && {{ $managed }})
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.nativeOperationCondition" -}}
{{- $path := printf "/self-hosted/api/v1%s" .path -}}
metadata.neurwerk_identity.method == {{ .method | toJson }} &&
{{- if .task }}
metadata.neurwerk_identity.path.matches({{ printf "^%s/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$" $path | toJson }})
{{- else }}
metadata.neurwerk_identity.path == {{ $path | toJson }}
{{- end }}
{{- if .websocket }}
&& {{ include "infra-agentgateway.nativeWebSocketCondition" . | trim | replace "\n" " " }}
{{- end }}
{{- end -}}

{{- define "infra-agentgateway.nativeWebSocketCondition" -}}
(request.method == "GET" && string(request.pathAndQuery) == request.path &&
 "upgrade" in request.headers && size(request.headers.raw()["upgrade"]) == 1 &&
 request.headers["upgrade"].matches("^[Ww][Ee][Bb][Ss][Oo][Cc][Kk][Ee][Tt]$") &&
 "connection" in request.headers && request.headers["connection"].matches("(?i)(^|,)[ ]*upgrade[ ]*(,|$)") &&
 "sec-websocket-version" in request.headers && request.headers["sec-websocket-version"] == "13" &&
 "sec-websocket-key" in request.headers && size(request.headers.raw()["sec-websocket-key"]) == 1 &&
 request.headers["sec-websocket-key"].matches("^[A-Za-z0-9+/]{22}==$") &&
 !("sec-websocket-protocol" in request.headers) && !("transfer-encoding" in request.headers) &&
 (!("content-length" in request.headers) || request.headers["content-length"] == "0"))
{{- end -}}

{{- define "infra-agentgateway.nativeProofContext" -}}
{"contract_version": 1,
 "request_id": metadata.neurwerk_identity.request_id,
 "principal_id": metadata.neurwerk_identity.principal_id,
 "policy_revision": metadata.neurwerk_identity.policy_revision,
 "binding_id": "self-hosted",
 "destination_id": {{ .binding.destination | toJson }},
 "operation_id": {{ .operation.id | toJson }}}
{{- end -}}
