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
{{- define "gdc-foundations-apps.environment" -}}
{{- required "environment is required (e.g., dev, stg, prd)" .Values.environment -}}
{{- end -}}

{{- define "gdc-foundations-apps.gitRepoURL" -}}
{{- required "git.repoURL is required" .Values.git.repoURL -}}
{{- end -}}

{{- define "gdc-foundations-apps.chartRepoURL" -}}
{{- if .Values.oci.enabled -}}
{{- required "oci.repoURL is required when oci.enabled is true" .Values.oci.repoURL -}}
{{- else -}}
{{- required "chartsGit.repoURL is required when oci.enabled is false" .Values.chartsGit.repoURL -}}
{{- end -}}
{{- end -}}
