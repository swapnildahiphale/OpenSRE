{{/*
Emit INTERNAL_SERVICE_SECRET env var for workloads that call config-service /api/v1/internal/*.
ESO profile: jwt secret from externalSecrets.contract.jwtSecret.
Self-hosted profile: opensre-config-service-env (same value as config-service pod).
*/}}
{{- define "opensre.internalServiceSecretEnv" -}}
{{- $js := .Values.externalSecrets.contract.jwtSecret -}}
{{- if .Values.externalSecrets.enabled }}
{{- include "opensre.requireJwtSecret" (dict "root" . "name" "INTERNAL_SERVICE_SECRET" "remoteRef" "internalServiceSecretRemoteRefKey") }}
- name: INTERNAL_SERVICE_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ $js.secretName | quote }}
      key: {{ $js.internalServiceSecretKey | quote }}
{{- else }}
- name: INTERNAL_SERVICE_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ required "secrets.configServiceEnv must name the Secret that holds INTERNAL_SERVICE_SECRET when externalSecrets.enabled=false" .Values.secrets.configServiceEnv | quote }}
      key: INTERNAL_SERVICE_SECRET
{{- end }}
{{- end }}

{{/*
Fail the render when External Secrets is on but nothing would create the given key.
*/}}
{{- define "opensre.requireJwtSecret" -}}
{{- $js := .root.Values.externalSecrets.contract.jwtSecret -}}
{{- if not $js.enabled }}
{{- fail (printf "%s has no source: External Secrets is on but externalSecrets.contract.jwtSecret is off. Enable the jwtSecret contract, or set externalSecrets.enabled=false and provide the Secrets named under secrets.*" .name) }}
{{- end }}
{{- if not (and $js.secretName (get $js .remoteRef)) }}
{{- fail (printf "%s has no source: set externalSecrets.contract.jwtSecret.secretName and .%s" .name .remoteRef) }}
{{- end }}
{{- end }}

{{/*
Emit INVESTIGATE_AUTH_TOKEN for callers of sre-agent /investigate (must match agent).
ESO: jwt secret. Self-hosted: opensre-sre-agent-env (optional secrets.investigateAuth override).
*/}}
{{- define "opensre.investigateAuthTokenEnv" -}}
{{- $ia := .Values.secrets.investigateAuth -}}
{{- $js := .Values.externalSecrets.contract.jwtSecret -}}
{{- if .Values.externalSecrets.enabled }}
{{- include "opensre.requireJwtSecret" (dict "root" . "name" "INVESTIGATE_AUTH_TOKEN" "remoteRef" "investigateAuthTokenRemoteRefKey") }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ $js.secretName | quote }}
      key: {{ $js.investigateAuthTokenKey | quote }}
{{- else }}
- name: INVESTIGATE_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ coalesce $ia.secretName .Values.secrets.sreAgentEnv | required "secrets.investigateAuth.secretName or secrets.sreAgentEnv must name the Secret that holds INVESTIGATE_AUTH_TOKEN when externalSecrets.enabled=false" | quote }}
      key: {{ $ia.secretKey | quote }}
{{- end }}
{{- end }}

{{/*
Emit SANDBOX_TOKEN_SECRET, the key that per-sandbox credentials are derived from.
Agent and sandbox-router only; never add it to a sandbox pod.
ESO: jwt secret. Self-hosted: opensre-sre-agent-env (optional secrets.sandboxToken override).
*/}}
{{- define "opensre.sandboxTokenSecretEnv" -}}
{{- $st := .Values.secrets.sandboxToken -}}
{{- $js := .Values.externalSecrets.contract.jwtSecret -}}
{{- if and .Values.externalSecrets.enabled $js.enabled }}
- name: SANDBOX_TOKEN_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ $js.secretName | quote }}
      key: {{ $js.sandboxTokenSecretKey | quote }}
{{- else if not .Values.externalSecrets.enabled }}
- name: SANDBOX_TOKEN_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ $st.secretName | default .Values.secrets.sreAgentEnv | quote }}  # pragma: allowlist secret
      key: {{ $st.secretKey | quote }}
{{- else }}
{{- fail "Sandbox mode with externalSecrets.enabled needs externalSecrets.contract.jwtSecret.enabled=true: it provides INVESTIGATE_AUTH_TOKEN and SANDBOX_TOKEN_SECRET" }}{{- /* pragma: allowlist secret */}}
{{- end }}
{{- end }}

{{/*
Emit ENCRYPTION_KEY for config-service (External Secrets profile; self-hosted reads it
through envFrom). A Secret managed outside the chart is allowed under its own name.
*/}}
{{- define "opensre.encryptionKeyEnv" -}}
{{- $ref := .Values.services.configService.encryptionKey -}}
{{- $ek := .Values.externalSecrets.contract.encryptionKey -}}
{{- if not (and $ref $ref.secretName $ref.secretKey) }}
{{- fail "ENCRYPTION_KEY has no source: set services.configService.encryptionKey.secretName and .secretKey" }}
{{- end }}
{{- if and (not $ek.enabled) (eq $ref.secretName $ek.secretName) }}
{{- fail (printf "ENCRYPTION_KEY has no source: externalSecrets.contract.encryptionKey.enabled=false, so nothing creates %q. Enable it, or point services.configService.encryptionKey.secretName at your own Secret" $ref.secretName) }}
{{- end }}
- name: ENCRYPTION_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $ref.secretName | quote }}
      key: {{ $ref.secretKey | quote }}
{{- end }}
