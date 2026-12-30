{{/*
Emit INTERNAL_SERVICE_SECRET env var for workloads that call config-service /api/v1/internal/*.
ESO profile: jwt secret from externalSecrets.contract.jwtSecret.
Self-hosted profile: opensre-config-service-env (same value as config-service pod).
*/}}
{{- define "opensre.internalServiceSecretEnv" -}}
{{- if .Values.externalSecrets.contract.jwtSecret.enabled }}
- name: INTERNAL_SERVICE_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalSecrets.contract.jwtSecret.secretName | quote }}
      key: {{ .Values.externalSecrets.contract.jwtSecret.internalServiceSecretKey | quote }}
{{- else if not .Values.externalSecrets.enabled }}
- name: INTERNAL_SERVICE_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ .Values.secrets.configServiceEnv | quote }}
      key: INTERNAL_SERVICE_SECRET
{{- end }}
{{- end }}

{{/*
Emit INVESTIGATE_AUTH_TOKEN for callers of sre-agent /investigate (must match agent).
ESO: jwt secret. Self-hosted: opensre-sre-agent-env (optional secrets.investigateAuth override).
*/}}
{{- define "opensre.investigateAuthTokenEnv" -}}
{{- $ia := .Values.secrets.investigateAuth -}}
{{- $js := .Values.externalSecrets.contract.jwtSecret -}}
{{- if and .Values.externalSecrets.enabled $js.enabled }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ $js.secretName | quote }}
      key: {{ $js.investigateAuthTokenKey | quote }}
{{- else if not .Values.externalSecrets.enabled }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      {{- if $ia.secretName }}
      name: {{ $ia.secretName | quote }}
      {{- else }}
      name: {{ .Values.secrets.sreAgentEnv | quote }}
      {{- end }}
      key: {{ $ia.secretKey | quote }}
{{- end }}
{{- end }}
