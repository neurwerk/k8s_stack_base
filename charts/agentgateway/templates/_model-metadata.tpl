{{/* Native CEL expands compact rows to the unchanged extProc v6 contract.
Keep the actual expression bounded, not the expanded runtime metadata map. */}}
{{- define "infra-agentgateway.modelBindingsExpression" -}}
{{- if le (len (toJson .modelBindings)) 16384 -}}
{{- .modelBindings | toJson -}}
{{- else -}}
{{- $names := keys .modelBindings | sortAlpha -}}
{{- $rows := list -}}
{{- $profiles := "" -}}
{{- range $index, $name := $names -}}
{{- $model := get $.modelBindings $name -}}
{{- $permissions := list -}}
{{- range $permission := $model.required_permissions -}}
{{- $permissions = append $permissions (ternary "null" (toJson $permission) (eq $permission (printf "model:%s:invoke" $name))) -}}
{{- end -}}
{{- $extra := "" -}}
{{- if $.copilot -}}
{{- $extra = printf ",%s" (toJson ($model.allowed_profiles | default list)) -}}
{{- $profiles = `, "allowed_profiles": v[6]` -}}
{{- end -}}
{{- $rows = append $rows (printf `names[%d]:[%s,[%s],%s,%s,%d,%s%s]` $index (toJson $model.upstream_model) (join "," $permissions) (toJson $model.content_tracing_enabled) (toJson ($model.allowed_reroutes | default list)) $index (toJson $model.normalize_stream_created) $extra) -}}
{{- end -}}
{{- $expression := printf `%s.with(names, {%s}.mapValues(v, {"upstream_model": v[0], "required_permissions": v[1].map(p, p == null ? "model:" + names[v[4]] + ":invoke" : p), "content_tracing_enabled": v[2], "allowed_reroutes": v[3], "normalize_stream_created": v[5]%s}))` (toJson $names) (join "," $rows) $profiles -}}
{{- if gt (len $expression) 16384 }}{{ fail "model bindings exceed native 16384-character expression limit" }}{{ end -}}
{{- $expression -}}
{{- end -}}
{{- end -}}

{{- define "infra-agentgateway.destinationPolicy" -}}
{{- $pii := dict -}}
{{- $selectors := dict "enforce" true "disabled" false "observe" "observe" -}}
{{- range .models }}{{ $_ := set $pii .name (get $selectors .piiMode) }}{{ end -}}
{{- merge (dict "contract_version" "4.1" "destination_kind" "model" "models" $pii) (deepCopy .attachmentPolicy) | mustToJson -}}
{{- end -}}

{{- define "infra-agentgateway.destinationPolicyExpression" -}}
{{- $inner := include "infra-agentgateway.destinationPolicy" . | fromJson -}}
{{- $pii := $inner.models -}}
{{- $literal := printf `%s.merge({"principal_id": metadata.neurwerk_identity.principal_id, "credential_context_version": metadata.neurwerk_identity.credential_context_version, "credential_id": metadata.neurwerk_identity.credential_id, "credential_kind": metadata.neurwerk_identity.credential_kind})` (toJson $inner) -}}
{{- if le (len $literal) 16384 -}}
{{- $literal -}}
{{- else -}}
{{- $fields := keys (omit .attachmentPolicy "pdf_modes" "pdf_max_rendered_pages") | sortAlpha -}}
{{- $rows := dict -}}
{{- range $model := .models -}}
{{- $row := list (get $pii $model.name) -}}
{{- range $field := $fields }}{{ $row = append $row (get (get $.attachmentPolicy $field) $model.name) }}{{ end -}}
{{- $_ := set $rows $model.name $row -}}
{{- end -}}
{{- $parts := list `"models": rows.mapValues(v, v[0])` -}}
{{- range $field := list "pdf_modes" "pdf_max_rendered_pages" -}}
{{- if hasKey $.attachmentPolicy $field -}}
{{- $parts = append $parts (printf `%q: %s` $field (toJson (get $.attachmentPolicy $field))) -}}
{{- end -}}
{{- end -}}
{{- range $index, $field := $fields -}}
{{- $parts = append $parts (printf `%q: rows.mapValues(v, v[%d])` $field (add1 $index)) -}}
{{- end -}}
{{- $expression := printf `%s.with(rows, {"contract_version": "4.1", "destination_kind": "model", %s, "principal_id": metadata.neurwerk_identity.principal_id, "credential_context_version": metadata.neurwerk_identity.credential_context_version, "credential_id": metadata.neurwerk_identity.credential_id, "credential_kind": metadata.neurwerk_identity.credential_kind})` (toJson $rows) (join ", " $parts) -}}
{{- if gt (len $expression) 16384 }}{{ fail "destination policy exceeds native 16384-character expression limit" }}{{ end -}}
{{- $expression -}}
{{- end -}}
{{- end -}}
