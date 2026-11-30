{{/*
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
*/ -}}
{{- define "p15-job-orchestrator.namespace" -}}
{{- $global := .Values.global | default dict -}}
{{- coalesce .Values.namespace $global.namespace .Release.Namespace -}}
{{- end -}}

{{- define "p15-job-orchestrator.projectId" -}}
{{- $global := .Values.global | default dict -}}
{{- default "test-project" $global.projectId -}}
{{- end -}}

{{- define "p15-job-orchestrator.registry" -}}
{{- $global := .Values.global | default dict -}}
{{- coalesce .Values.registry $global.registry "harbor.gdc.local/blueprint-images" -}}
{{- end -}}

{{- define "p15-job-orchestrator.labels" -}}
{{- $global := .Values.global | default dict -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: p15-job-orchestrator
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- if $global.commonLabels }}
{{ toYaml $global.commonLabels }}
{{- end }}
{{- end -}}

{{- define "p15-job-orchestrator.imagePullSecrets" -}}
{{- $global := .Values.global | default dict -}}
{{- $secrets := $global.imagePullSecrets | default list -}}
{{- if $secrets }}
imagePullSecrets:
{{- range $s := $secrets }}
{{- if kindIs "map" $s }}
  - name: {{ $s.name | quote }}
{{- else }}
  - name: {{ $s | toString | quote }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}
