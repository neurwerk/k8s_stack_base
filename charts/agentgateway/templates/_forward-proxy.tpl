{{- define "infra-agentgateway.inspectionTimeout" -}}
{{- if .Values.docling.enabled -}}
{{- printf "%ds" (add .Values.docling.syncWaitSeconds 615 30) -}}
{{- else -}}
{{- .Values.guardrails.llmPolicyEngine.extProcTimeout -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.tunnelDestinations" -}}
{{- $hosts := (include "infra-agentgateway.copilotProfile" . | fromJson).inspectionHosts -}}
{{- range include "infra-agentgateway.aiBindings" . | fromJsonArray -}}
{{- if .inspect }}{{ $hosts = append $hosts .host }}{{ end -}}
{{- end -}}
{{- $destinations := dict "inspect" (sortAlpha $hosts) -}}
{{- if .Values.aiGateway.publicPassthrough.enabled -}}
{{- $_ := set $destinations "publicExcept" (include "infra-agentgateway.publicTunnelReservedHosts" . | fromJsonArray) -}}
{{- if gt (len (toJson .Values.aiGateway.publicPassthrough.reviewedHosts)) 15000 }}{{ fail "reviewedHosts exceeds the tunnel logging budget" }}{{ end -}}
{{- end -}}
{{- $timeout := include "infra-agentgateway.inspectionTimeout" . -}}
{{- if not (regexMatch `^[1-9][0-9]{0,3}s$` $timeout) }}{{ fail "proxy.challenge requires extProcTimeout in whole seconds" }}{{ end -}}
{{/* Leave time for the inspected request to reach the provider after the last processor reply. */}}
{{- $idle := add 30 (max 630 (trimSuffix "s" $timeout | int)) -}}
{{- if gt $idle 7200 }}{{ fail "proxy.challenge requires extProcTimeout plus 30 seconds to fit in two hours" }}{{ end -}}
{{- set $destinations "idleSeconds" $idle | mustToJson -}}
{{- end -}}

{{- define "infra-agentgateway.proxyAccessPolicy" -}}
{{- $cfg := .Values.aiGateway -}}
{{- $policy := dict "signer" $cfg.proxy.signerSecretName -}}
{{- if $cfg.copilotProxy.enabled -}}
{{- $private := pick $cfg.copilotProxy "hostname" "networkMode" "traefikIngress" -}}
{{- if not $cfg.copilotProxy.traefikIngress }}{{ $_ := set $private "hostIP" $cfg.copilotProxy.hostIP }}{{ end -}}
{{- $_ := set $private "allowedSourceCIDRs" (sortAlpha $cfg.copilotProxy.allowedSourceCIDRs) -}}
{{- $_ := set $policy "private" $private -}}
{{- end -}}
{{- if $cfg.proxy.enabled -}}
{{- $https := pick $cfg.proxy "hostname" "port" "publicPort" "tlsSecretName" -}}
{{- $peers := list -}}
{{- range $cfg.proxy.ingressPeers }}{{ $peers = append $peers (mustToJson .) }}{{ end -}}
{{- $_ := set $https "ingressPeers" (sortAlpha (uniq $peers)) -}}
{{- $_ := set $policy "https" $https -}}
{{- end -}}
{{- if $cfg.publicPassthrough.enabled -}}
{{- $_ := set $policy "reserved" (include "infra-agentgateway.publicTunnelReservedHosts" . | fromJsonArray) -}}
{{- $_ := set $policy "blockedCIDRs" (include "infra-agentgateway.publicTunnelBlockedCIDRs" . | fromJsonArray) -}}
{{- if $cfg.proxy.challenge }}{{ $_ := set $policy "reviewed" (sortAlpha $cfg.publicPassthrough.reviewedHosts) }}{{ end -}}
{{- end -}}
{{- $policy | mustToJson -}}
{{- end -}}

{{- define "infra-agentgateway.forwardProxyContainer" -}}
{{- $handler := .Values.infraAgentgatewayWrapper.forwardProxy -}}
- name: forward-proxy
  image: {{ required "proxy.challenge requires the pinned forwardProxy.image" $handler.image | quote }}
  imagePullPolicy: IfNotPresent
  command: [python, -IB, -m, agentgateway_extproc.controllers.forward_proxy]
  env:
    - name: EXTPROC_FORWARD_PROXY
      valueFrom:
        configMapKeyRef: {name: forward-proxy-policy, key: destinations.json}
    - name: EXTPROC_FORWARD_PROXY_REVISION
      valueFrom:
        fieldRef: {fieldPath: "metadata.annotations['neurwerk.com/ai-gateway-config']"}
    - name: EXTPROC_LOG_LEVEL
      value: {{ ternary "DEBUG" "WARNING" (and .Values.aiGateway.copilotProxy.enabled (eq (.Values.aiGateway.copilotProxy.requestLogLevel | default "info") "debug")) | quote }}
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities: {drop: [ALL]}
    seccompProfile: {type: RuntimeDefault}
  resources:
    {{- toYaml $handler.resources | nindent 4 }}
  readinessProbe:
    exec:
      command: [python, -IBS, -c, "import socket; socket.create_connection(('127.0.0.1',3130),1).close()"]
    periodSeconds: 5
    timeoutSeconds: 3
{{- end -}}

{{- define "infra-agentgateway.tunnelListener" -}}
- name: tunnel
  protocol: HTTP
  port: 3129
  allowedRoutes: {namespaces: {from: Same}}
{{- end -}}

{{- define "infra-agentgateway.sensitiveHeaders" -}}
[authorization-neurwerk, x-neurwerk-authorization, x-neurwerk-credential-mode, x-api-key, x-goog-api-key, api-key, cookie, set-cookie, x-neurwerk-ws-context, x-neurwerk-ws-proof, x-neurwerk-ws-check{{ if .Values.aiGateway.proxy.challenge }}, proxy-authorization, x-neurwerk-tunnel{{ end }}]
{{- end -}}

{{- define "infra-agentgateway.proxyRemovals" -}}
{{- $fields := list "http.path" "http.host" "url.full" "url.path" "url.query" "tls.sni" "error" "reason" "src.addr" "src.identity"
    "connection.id" "request.id" "gen_ai.response.id" "mcp.session.id" "agentgateway.user" "agentgateway.group"
    "agentgateway.session" "jwt.sub" -}}
{{- if eq . "passthrough" -}}
{{/* Fluent Bit groups completed and failed public tunnels by SNI. */}}
{{- $fields = append (without $fields "tls.sni") "endpoint" -}}
{{- end -}}
{{- if eq . "trace" -}}
{{- concat $fields (list "client.address" "server.address" "gen_ai.response.model") | toJson -}}
{{- else -}}
{{- concat $fields (list "trace.id" "span.id") | toJson -}}
{{- end -}}
{{- end -}}
