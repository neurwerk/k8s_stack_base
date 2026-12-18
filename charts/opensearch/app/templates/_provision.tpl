{{/* Remove the fallback files when every supported image supplies opensearch-provision.
     A failed packaged operation must never be attempted a second time via the fallback. */}}
{{- define "monitor-opensearch.provision" -}}
- /bin/bash
- -c
- |
  set -euo pipefail
  if command -v opensearch-provision >/dev/null; then
    exec opensearch-provision {{ .operation }}
  fi
  {{- if or (eq .operation "user") (eq .operation "archive") }}
  python3 -u - {{ .operation }} <<'PY'
{{ required "missing legacy readiness check" (.files.Get "files/legacy/ready.py") | trimSuffix "\n" | indent 2 }}
  PY
  {{- end }}
  {{- if eq .operation "user" }}
  exec upsert-opensearch-user
  {{- else }}
  exec python3 -u - <<'PY'
{{ required "missing legacy provisioning hook" (.files.Get (printf "files/legacy/%s.py" .operation)) | trimSuffix "\n" | indent 2 }}
  PY
  {{- end }}
{{- end }}
