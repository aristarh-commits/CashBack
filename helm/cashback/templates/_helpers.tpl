{{/* =====================================================================
     Common helpers — names, labels, image refs.
     ===================================================================== */}}

{{/* Chart-derived release prefix. */}}
{{- define "cashback.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "cashback.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "cashback.serviceAccount" -}}
{{- default (include "cashback.fullname" .) .Values.global.serviceAccount.name -}}
{{- end -}}

{{/* Component-specific helpers. Pass the component values via $.Values.<name>. */}}
{{- define "cashback.componentName" -}}
{{- printf "%s-%s" (include "cashback.fullname" .root) .name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "cashback.commonLabels" -}}
app.kubernetes.io/name: {{ include "cashback.fullname" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/version: {{ default .root.Chart.AppVersion .root.Values.image.tag | toString | trunc 63 | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
helm.sh/chart: {{ include "cashback.chart" .root }}
app.kubernetes.io/part-of: cashback
{{- if .component }}
app.kubernetes.io/component: {{ .component }}
{{- end }}
{{- end -}}

{{- define "cashback.componentSelector" -}}
app.kubernetes.io/name: {{ include "cashback.fullname" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* Resolve the image reference for a component. Order:
     1. <component>.image.repository if set (full path expected)
     2. {image.registry}/{image.repository}/<component>
     The app registry is deliberately not under `global`: see values.yaml.
     Tag: <component>.image.tag → image.tag → .Chart.AppVersion. In git the
     appVersion is the placeholder 0.0.0-dev, which no registry has: CI
     pushes images as :<commit sha>, so the tag must be given explicitly
     (or baked in by `APP_VERSION=<sha> scripts/helm-package.sh`). */}}
{{- define "cashback.image" -}}
{{- $registry := default .root.Values.image.registry .root.Values.global.imageRegistry -}}
{{- $defaultRepo := printf "%s/%s/%s" $registry .root.Values.image.repository .name -}}
{{- $repo := default $defaultRepo .image.repository -}}
{{- $tag := default (default .root.Chart.AppVersion .root.Values.image.tag) .image.tag -}}
{{- if eq $tag "0.0.0-dev" -}}
{{- fail "image.tag is required: the commit sha CI pushed the images with (--set image.tag=<sha>)" -}}
{{- end -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end -}}

{{/* For containers that answer HTTP requests. The ingress controller and
     kube-proxy learn about a stopping pod with a delay (Traefik: up to 2 s).
     Without the pause the pod was already gone by then, and a request sent to
     its address waited for a connection until the client gave up. */}}
{{- define "cashback.drain" -}}
lifecycle:
  preStop:
    exec: { command: [sleep, "5"] }
{{- end }}

{{/* Settings every pod shares. enableServiceLinks is off: Kubernetes would
     add <SERVICE>_PORT=tcp://… variables of every Service in the namespace,
     and the services read their settings from the environment. */}}
{{- define "cashback.podDefaults" -}}
serviceAccountName: {{ include "cashback.serviceAccount" . }}
automountServiceAccountToken: false
enableServiceLinks: false
{{- with .Values.global.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.global.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.global.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.global.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* A changed ConfigMap / inline Secret restarts the pods that read it.
     Secrets of the external-secrets operator are not visible here. */}}
{{- define "cashback.configChecksum" -}}
checksum/config: {{ include (print .Template.BasePath "/configmap.yaml") . | sha256sum }}
{{- if not .Values.externalSecrets.enabled }}
checksum/secrets: {{ include (print .Template.BasePath "/secret.yaml") . | sha256sum }}
{{- end }}
{{- end -}}

{{/* initContainers that hold a pod until the Postgres schema is not older
     than this release (the migration Job brings it there): new pods never
     run on an old schema, the old ones keep serving meanwhile. */}}
{{- define "cashback.waitForSchema" -}}
{{- if .Values.migrations.enabled -}}
initContainers:
  - name: wait-for-schema
    image: {{ include "cashback.image" (dict "root" . "name" "db-migrations" "image" .Values.migrations.image) }}
    imagePullPolicy: {{ .Values.global.imagePullPolicy }}
    args: ["wait"]
    env:
      - name: POSTGRES_DSN
        valueFrom:
          secretKeyRef: { name: {{ include "cashback.secretName" . }}, key: POSTGRES_DSN }
      {{- with include "cashback.postgresTlsEnv" . }}
      {{- . | nindent 6 }}
      {{- end }}
    resources:
      {{- toYaml .Values.migrations.resources | nindent 6 }}
    securityContext:
      {{- toYaml .Values.global.containerSecurityContext | nindent 6 }}
    {{- with include "cashback.datastoreCaMount" . }}
    volumeMounts:
      {{- . | nindent 6 }}
    {{- end }}
{{- end -}}
{{- end -}}

{{/* Where a datastore lives: the demo one of this release or config.*. */}}
{{- define "cashback.demoStore" -}}
{{- $demo := .root.Values.demoDatastores -}}
{{- if and $demo.enabled (index $demo .store).enabled -}}
{{- include "cashback.componentName" (dict "root" .root "name" .name) -}}
{{- end -}}
{{- end -}}

{{- define "cashback.postgresHost" -}}
{{- default .Values.config.postgresHost (include "cashback.demoStore" (dict "root" . "store" "postgres" "name" "postgres")) -}}
{{- end -}}

{{- define "cashback.redisHost" -}}
{{- default .Values.config.redisHost (include "cashback.demoStore" (dict "root" . "store" "redis" "name" "redis")) -}}
{{- end -}}

{{- define "cashback.clickhouseHost" -}}
{{- default .Values.config.clickhouseHost (include "cashback.demoStore" (dict "root" . "store" "clickhouse" "name" "clickhouse")) -}}
{{- end -}}

{{- define "cashback.kafkaBootstrapServers" -}}
{{- $port := ternary "9092" "9095" (eq .Values.config.kafkaSecurityProtocol "PLAINTEXT") -}}
{{- with include "cashback.demoStore" (dict "root" . "store" "kafka" "name" "kafka") }}{{ . }}:{{ $port }}{{ else }}{{ .Values.config.kafkaBootstrapServers }}{{ end -}}
{{- end -}}

{{/* config.kafkaSecurityProtocol, checked together with everything it and
     clickhouseSecure need: a mistake stops `helm upgrade`, not the pods. */}}
{{- define "cashback.kafkaSecurityProtocol" -}}
{{- $config := .Values.config -}}
{{- $protocol := $config.kafkaSecurityProtocol -}}
{{- if not (has $protocol (list "PLAINTEXT" "SSL" "SASL_PLAINTEXT" "SASL_SSL")) -}}
{{- fail (printf "config.kafkaSecurityProtocol: %q is not PLAINTEXT, SSL, SASL_PLAINTEXT or SASL_SSL" $protocol) -}}
{{- end -}}
{{- if not (has $config.kafkaSaslMechanism (list "SCRAM-SHA-512" "SCRAM-SHA-256" "PLAIN")) -}}
{{- fail (printf "config.kafkaSaslMechanism: %q is not SCRAM-SHA-512, SCRAM-SHA-256 or PLAIN" $config.kafkaSaslMechanism) -}}
{{- end -}}
{{- if and $config.clickhouseSecure (eq (toString $config.clickhouseHttpPort) "8123") -}}
{{- fail "config.clickhouseSecure needs config.clickhouseHttpPort of the HTTPS interface (8443), not 8123" -}}
{{- end -}}
{{- if and (ne $protocol "PLAINTEXT") (include "cashback.demoStore" (dict "root" . "store" "kafka" "name" "kafka")) -}}
{{- if or (ne $protocol "SASL_SSL") (ne $config.kafkaSaslMechanism "PLAIN") (not .Values.demoDatastores.tlsSecret) -}}
{{- fail "the demo Kafka offers only SASL_SSL with kafkaSaslMechanism PLAIN, and needs demoDatastores.tlsSecret" -}}
{{- end -}}
{{- end -}}
{{- $protocol -}}
{{- end -}}

{{/* config.datastoreCaCert as a file, in every container that connects to a
     datastore: items of its volumeMounts and of the pod's volumes. */}}
{{- define "cashback.datastoreCaFile" -}}
/etc/cashback/datastore-ca/ca.crt
{{- end -}}

{{- define "cashback.datastoreCaMount" -}}
{{- if .Values.config.datastoreCaCert -}}
- { name: datastore-ca, mountPath: {{ dir (include "cashback.datastoreCaFile" .) }}, readOnly: true }
{{- end }}
{{- end -}}

{{- define "cashback.datastoreCaVolume" -}}
{{- if .Values.config.datastoreCaCert -}}
- name: datastore-ca
  configMap: { name: {{ include "cashback.componentName" (dict "root" . "name" "datastore-ca") }} }
{{- end }}
{{- end -}}

{{/* PGSSLROOTCERT, only for the modes that verify: libpq turns `require`
     into verify-ca as soon as it is given a CA. */}}
{{- define "cashback.postgresCaFile" -}}
{{- if and .Values.config.datastoreCaCert (hasPrefix "verify-" .Values.config.postgresSslMode) -}}
{{- include "cashback.datastoreCaFile" . -}}
{{- end -}}
{{- end -}}

{{/* The same for a container that reads only POSTGRES_DSN, not the ConfigMap. */}}
{{- define "cashback.postgresTlsEnv" -}}
{{- with .Values.config.postgresSslMode -}}
- { name: PGSSLMODE, value: {{ . | quote }} }
{{- end }}
{{- with include "cashback.postgresCaFile" . }}
- { name: PGSSLROOTCERT, value: {{ . | quote }} }
{{- end }}
{{- end -}}

{{- define "cashback.schemaRegistryUrl" -}}
{{- with include "cashback.demoStore" (dict "root" . "store" "schemaRegistry" "name" "schema-registry") }}http://{{ . }}:8081{{ else }}{{ .Values.config.schemaRegistryUrl }}{{ end -}}
{{- end -}}

{{- define "cashback.mlflowTrackingUri" -}}
{{- if or .Values.mlflow.enabled (include "cashback.demoStore" (dict "root" . "store" "mlflow" "name" "mlflow")) -}}
http://{{ include "cashback.componentName" (dict "root" . "name" "mlflow") }}:5000
{{- else -}}
{{- .Values.config.mlflowTrackingUri -}}
{{- end -}}
{{- end -}}

{{/* A value inside a URL: a password may hold any character. */}}
{{- define "cashback.urlEncode" -}}
{{- . | toString | urlquery | replace "+" "%20" -}}
{{- end -}}

{{/* ConfigMap reference name (one shared CM for env wiring). */}}
{{- define "cashback.configMapName" -}}
{{- printf "%s-config" (include "cashback.fullname" .) -}}
{{- end -}}

{{- define "cashback.secretName" -}}
{{- printf "%s-secrets" (include "cashback.fullname" .) -}}
{{- end -}}

{{/* Airflow's metadata DB, session key and admin password: only its pods. */}}
{{- define "cashback.airflowSecretName" -}}
{{- printf "%s-airflow" (include "cashback.fullname" .) -}}
{{- end -}}

{{/* Settings of an MLflow server the release runs. It refuses requests whose
     Host it does not know: the pods use the Service name, port-forward —
     localhost. Its job workers are not used here, anyone could start a job in
     them, and they take 1.5 GB. */}}
{{- define "cashback.mlflowServerEnv" -}}
{{- if not (hasKey (.Values.mlflow.env | default dict) "MLFLOW_SERVER_ALLOWED_HOSTS") }}
- name: MLFLOW_SERVER_ALLOWED_HOSTS
  value: {{ printf "%s:5000,localhost:*,127.0.0.1:*" (include "cashback.componentName" (dict "root" . "name" "mlflow")) | quote }}
{{- end }}
- { name: MLFLOW_SERVER_ENABLE_JOB_EXECUTION, value: "false" }
- { name: MLFLOW_DISABLE_TELEMETRY, value: "true" }
{{- end -}}

{{/* MLflow's metadata DB and S3 keys: only the MLflow server. */}}
{{- define "cashback.mlflowSecretName" -}}
{{- printf "%s-mlflow" (include "cashback.fullname" .) -}}
{{- end -}}

{{/* Auth keys live in their own Secret (B19): the shared one above is
     mounted whole (envFrom) into every workload, this one only key by key
     (secretKeyRef) into the Deployments that need each key. */}}
{{- define "cashback.authSecretName" -}}
{{- printf "%s-auth" (include "cashback.fullname" .) -}}
{{- end -}}

{{/* A secret value from values.yaml: required, at least .min bytes, not a
     public placeholder (the services refuse those at startup anyway; this
     fails `helm install` before anything is rolled out).
     Usage: include "cashback.secretValue" (dict "key" "secrets.jwtSecret"
            "value" .Values.secrets.jwtSecret "min" 32) */}}
{{- define "cashback.secretValue" -}}
{{- $hint := printf "%s is required unless externalSecrets.enabled=true (e.g. openssl rand -hex 32)" .key -}}
{{- $value := required $hint .value | toString -}}
{{- if lt (len (trim $value)) (int .min) -}}
{{- fail (printf "%s must be at least %d bytes" .key (int .min)) -}}
{{- end -}}
{{- $placeholders := list "admin" "dev-secret-change-me" "please-change-me" "change-me" "changeme" "secret" "test-secret" -}}
{{- if has (lower (trim $value)) $placeholders -}}
{{- fail (printf "%s is a known default value" .key) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/* env entry reading one key of the auth Secret. */}}
{{- define "cashback.authSecretEnv" -}}
- name: {{ .key }}
  valueFrom:
    secretKeyRef:
      name: {{ include "cashback.authSecretName" .root }}
      key: {{ .key }}
{{- end -}}
