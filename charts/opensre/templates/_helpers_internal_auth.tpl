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
*/}}
{{- define "opensre.investigateAuthTokenEnv" -}}
{{- if .Values.externalSecrets.contract.jwtSecret.enabled }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalSecrets.contract.jwtSecret.secretName | quote }}
      key: {{ .Values.externalSecrets.contract.jwtSecret.investigateAuthTokenKey | quote }}
{{- else if not .Values.externalSecrets.enabled }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ .Values.secrets.sreAgentEnv | quote }}
      key: INVESTIGATE_AUTH_TOKEN
{{- end }}
{{- end }}
