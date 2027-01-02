{{- define "opensre.fullname" -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "opensre.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name | quote }}
app.kubernetes.io/instance: {{ .Release.Name | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service | quote }}
{{- end -}}

{{/*
Per-process limits for server_simple.py, per team (ignored by server.py / sandbox mode).
*/}}
{{- define "opensre.simpleModeRateLimitEnv" -}}
{{- $rl := .Values.services.agent.simpleModeAuth.rateLimits -}}
- name: SIMPLE_MODE_INVESTIGATE_RATE_LIMIT
  value: {{ $rl.investigatePerMinute | quote }}
- name: SIMPLE_MODE_MEMORY_SEARCH_RATE_LIMIT
  value: {{ $rl.memorySearchPerMinute | quote }}
- name: SIMPLE_MODE_MESSAGE_RATE_LIMIT
  value: {{ $rl.messagesPerMinute | quote }}
- name: SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS
  value: {{ $rl.windowSeconds | quote }}
- name: SIMPLE_MODE_MAX_CONCURRENT_INVESTIGATIONS
  value: {{ $rl.maxConcurrentInvestigations | quote }}
{{- end -}}

{{/*
What the agent's shell may use beyond its session (server_simple.py only).
*/}}
{{- define "opensre.simpleModeScopeEnv" -}}
{{- $auth := .Values.services.agent.simpleModeAuth -}}
- name: AGENT_CHILD_ENV_ALLOW
  value: {{ join "," $auth.shellEnvAllow | quote }}
- name: ALLOWED_DOWNLOAD_HOSTS
  value: {{ join "," $auth.allowedDownloadHosts | quote }}
- name: SIMPLE_MODE_SINGLE_TEAM
  value: {{ $auth.singleTeam | quote }}
- name: AGENT_SESSION_IDLE_SECONDS
  value: {{ $auth.sessionIdleSeconds | quote }}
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

{{/* Always set, so a key of the same name in an env Secret cannot switch preview on. */}}
{{- define "opensre.mcpPreviewEnv" -}}
{{- $preview := .Values.services.configService.mcpPreview | default dict }}{{/* pragma: allowlist secret */ -}}
- name: MCP_PREVIEW_ENABLED
  value: {{ eq (toString $preview.enabled) "true" | quote }}  # pragma: allowlist secret
- name: MCP_PREVIEW_ALLOWED_COMMANDS
  value: {{ $preview.allowedCommands | default "" | quote }}  # pragma: allowlist secret
{{- end }}
