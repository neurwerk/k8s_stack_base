{{/*
Keep tool schemas in one JSON attribute: flattening loses empty lists and can
exhaust span attribute limits for large schemas. request.body is the snapshot
after HTTP policies (including extProc), before provider translation. Never use
response.body: it can contain restored content and does not assemble SSE calls.
*/}}
{{- define "infra-agentgateway.llmTraceInput" -}}
toJson({"messages": llm.prompt}.merge(default(
  [json(request.body)].map(body, {
    "tools": default(body.tools, []),
    "tool_choice": default(body.tool_choice, null),
    "parallel_tool_calls": default(body.parallel_tool_calls, null),
    "functions": default(body.functions, null),
    "function_call": default(body.function_call, null),
    "toolConfig": default(body.toolConfig, null)
  })[0], {})))
{{- end -}}

{{/* Agent session headers describe grouping, never identity. */}}
{{- define "infra-agentgateway.llmTraceSession" -}}
(has(metadata.neurwerk_identity) && has(metadata.neurwerk_identity.principal_id)
  ? metadata.neurwerk_identity.principal_id
  : has(metadata.neurwerk_admission) && has(metadata.neurwerk_admission.principal_id)
    ? metadata.neurwerk_admission.principal_id : null).with(principal,
  default(request.agent.session, "").with(session,
  type(principal) == string && size(principal) > 0 &&
  type(session) == string && size(session) > 0
    ? "agent:" + sha256.encode(toJson([principal, session]))
    : has(metadata.neurwerk_identity) && has(metadata.neurwerk_identity.request_id)
      ? metadata.neurwerk_identity.request_id
      : has(metadata.neurwerk_admission) && has(metadata.neurwerk_admission.request_id)
        ? metadata.neurwerk_admission.request_id : null))
{{- end -}}

{{- define "infra-agentgateway.llmTraceOutput" -}}
(has(llm.requestModel) ? toJson({
  "messages": default(llm.completion, []).map(c, {"role": "assistant", "content": c}),
  "tool_calls": default(llm.toolCalls, null)
}) : null)
{{- end -}}

{{/* A dedicated trace-only span can gate content in its filter. The shared
gateway also emits spans without content, so gate its two content fields here. */}}
{{- define "infra-agentgateway.modelTraceAttributes" -}}
{{- $fields := include "infra-agentgateway.aiTelemetry" .root | fromYaml -}}
{{- $content := dict "gen_ai.prompt" (include "infra-agentgateway.llmTraceInput" .root) "gen_ai.completion" (include "infra-agentgateway.llmTraceOutput" .root) -}}
{{- range $key, $expression := $content -}}
{{- if $.contentCondition -}}
{{- $expression = printf `(%s) ? %s : null` $.contentCondition $expression -}}
{{- end -}}
{{- $_ := set $fields $key $expression -}}
{{- end -}}
{{- $_ := set $fields "gen_ai.usage.cost" `has(llm.cost) ? double(llm.cost.total) : null` -}}
{{- $_ := set $fields "langfuse.session.id" (include "infra-agentgateway.llmTraceSession" .root) -}}
{{- toYaml $fields -}}
{{- end -}}
