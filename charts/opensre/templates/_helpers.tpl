{{- define "opensre.fullname" -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opensre.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name | quote }}
app.kubernetes.io/instance: {{ .Release.Name | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service | quote }}
{{- end -}}

{{/*
Per-process rate limits for server_simple.py (ignored by server.py / sandbox mode).
*/}}
{{- define "opensre.simpleModeRateLimitEnv" -}}
{{- $rl := .Values.services.agent.simpleModeAuth.rateLimits -}}
- name: SIMPLE_MODE_INVESTIGATE_RATE_LIMIT
  value: {{ $rl.investigatePerMinute | quote }}
- name: SIMPLE_MODE_MEMORY_SEARCH_RATE_LIMIT
  value: {{ $rl.memorySearchPerMinute | quote }}
- name: SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS
  value: {{ $rl.windowSeconds | quote }}
{{- end -}}

{{/*
Wall-clock investigation limits (server_simple.py backstop + agent.py receive_messages).
*/}}
{{- define "opensre.agentInvestigationTimeoutEnv" -}}
{{- $t := .Values.services.agent.simpleModeAuth.investigationTimeout -}}
- name: AGENT_TIMEOUT_SECONDS
  value: {{ $t.agentTimeoutSeconds | quote }}
- name: AGENT_TURN_TIMEOUT_GRACE_SECONDS
  value: {{ $t.turnTimeoutGraceSeconds | quote }}
{{- end -}}