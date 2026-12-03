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
{{- if not (and .Values.docling.enabled (eq .Values.docling.mode "internal")) }}{{ fail "native document routing requires internal Docling" }}{{ end -}}
{{- $attachments := .Values.documentAttachments -}}
{{- $bindings = append $bindings (dict
  "id" "docling" "label" "Docling Standard" "destination" "self-hosted/docling-standard"
  "profile" "docling-serve-v1" "credentialHeader" "x-api-key"
  "upstreamURL" "https://docling.docling.svc.cluster.local"
  "runtimeSecretRef" $selfHosted.document.runtimeSecretRef
  "limits" (dict "max_request_bytes" 58720256 "max_file_bytes" (min 20971520 $attachments.fileBytes)
    "max_total_file_bytes" (min 41943040 $attachments.totalBytes))
  "operations" (list
    (dict "id" "document-file" "method" "POST" "path" "/document/file" "upstreamPath" "/v1/convert/file")
    (dict "id" "document-source" "method" "POST" "path" "/document/source" "upstreamPath" "/v1/convert/source")
    (dict "id" "document-file-async" "method" "POST" "path" "/document/file/async" "upstreamPath" "/v1/convert/file/async")
    (dict "id" "document-source-async" "method" "POST" "path" "/document/source/async" "upstreamPath" "/v1/convert/source/async")
    (dict "id" "document-status" "method" "GET" "path" "/document/status" "upstreamPath" "/v1/status/poll")
    (dict "id" "document-result" "method" "GET" "path" "/document/result" "upstreamPath" "/v1/result"))) -}}
{{- end -}}
{{- range $binding := $bindings -}}
{{- $url := urlParse $binding.upstreamURL -}}
{{- if not (regexMatch `^https?://[a-z0-9][a-z0-9.-]*(:[1-9][0-9]{0,4})?/?$` $binding.upstreamURL) }}{{ fail "native runtime upstreamURL must be a fixed HTTP(S) origin" }}{{ end -}}
{{- $host := first (splitList ":" $url.host) -}}
{{- if or (eq $host "localhost") (hasSuffix ".localhost" $host) (and (eq $url.scheme "http") (not (regexMatch `^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$` $host))) }}{{ fail "native runtimes require HTTPS or an explicit private HTTP IPv4 address" }}{{ end -}}
{{- $port := ternary 443 80 (eq $url.scheme "https") -}}
{{- if contains ":" $url.host }}{{ $port = int (last (splitList ":" $url.host)) }}{{ end -}}
{{- if gt $port 65535 }}{{ fail "native runtime port must be at most 65535" }}{{ end -}}
{{- $_ := set $binding "host" $host -}}{{- $_ := set $binding "port" $port -}}
{{- $_ := set $binding "tls" (eq $url.scheme "https") -}}
{{- $_ := set $binding "requiredPermissions" (list "llm:invoke" (printf "model:%s:invoke" $binding.destination)) -}}
{{- end -}}
{{- $bindings | toJson -}}
{{- end -}}

{{- define "infra-agentgateway.nativeOperationCondition" -}}
{{- $path := printf "/self-hosted/api/v1%s" .path -}}
metadata.neurwerk_identity.method == {{ .method | toJson }} &&
{{- if eq .method "GET" }}
metadata.neurwerk_identity.path.matches({{ printf "^%s/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$" $path | toJson }})
{{- else }}
metadata.neurwerk_identity.path == {{ $path | toJson }}
{{- end }}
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
