{{- define "agentgateway-extproc.websocketEnabled" -}}
{{- $enabled := false -}}
{{- if .Values.aiGateway.enabled -}}
  {{- range $group := list "external-api-providers" "external-subscription-providers" -}}
    {{- range index $.Values $group -}}
      {{- if and (eq .enabled true) (eq .websocket true) -}}
        {{- $enabled = true -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if $enabled }}true{{ end -}}
{{- end -}}
