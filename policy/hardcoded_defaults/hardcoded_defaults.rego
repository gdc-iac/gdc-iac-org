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

# Rendered-manifest pass for Issue #131 (paired with scripts/check-hardcoded-defaults.py
# raw template/source scanning). Enforced by scripts/test-charts.sh for every chart that
# supplies a ci/*-values.yaml fixture so sentinel-rendered manifests cannot leak hardcoded
# zones, projects, domains, or registries.

package hardcoded_defaults

import rego.v1

_banned_substrings := [
  {
    "id": "lab-fqdn",
    "regex": `(?i)(org-12345|google\.gdch\.test|\.gdc\.test)`,
    "reason": "hardcoded lab FQDN/org identifier",
  },
  {
    "id": "fake-gdc-domain",
    "regex": `(?i)(harbor\.gdc\.local|\.gdc\.local\b|objectstorage\.gdc\.goog)`,
    "reason": "hardcoded placeholder GDC domain or registry",
  },
  {
    "id": "public-cloud-registry",
    "regex": `(?i)(docker\.pkg\.dev|gcr\.io/private-cloud-staging|gcr\.io/distroless)`,
    "reason": "public cloud container registry",
  },
  {
    "id": "public-gcp-endpoint",
    "regex": `(?i)aiplatform\.googleapis\.com`,
    "reason": "non-configurable public GCP API endpoint",
  },
  {
    "id": "example-identity",
    "regex": `(?i)@example\.com\b`,
    "reason": "placeholder @example.com identity",
  },
]

_banned_namespaces := {
  "test-project",
  "my-gdc-project",
  "my-db-project",
  "your-project-id",
}

_banned_regions := {
  "zone1",
  "us-central1",
  "us-east1-c",
  "us-east-1",
}

_project_env_names := {
  "PROJECT_ID",
  "GOOGLE_PROJECT",
  "GDC_PROJECT_ID",
  "NAMESPACE",
}

_region_env_names := {
  "S3_REGION",
  "REGION",
  "GOOGLE_REGION",
  "LOCATION",
  "GDCH_ZONE",
}

_is_loopback_host_alias(path) if {
  some i
  path[i] == "hostAliases"
}

deny contains msg if {
  walk(input, [path, value])
  is_string(value)
  not _is_loopback_host_alias(path)
  some rule in _banned_substrings
  regex.match(rule.regex, value)
  msg := sprintf(
    "%s/%s contains %s (%s) at %s: %q",
    [object.get(input, "kind", "<unknown>"), object.get(object.get(input, "metadata", {}), "name", "<unnamed>"), rule.reason, rule.id, concat(".", [sprintf("%v", [p]) | some p in path]), value],
  )
}

deny contains msg if {
  ns := input.metadata.namespace
  ns in _banned_namespaces
  msg := sprintf(
    "%s/%s renders placeholder metadata.namespace %q",
    [object.get(input, "kind", "<unknown>"), object.get(object.get(input, "metadata", {}), "name", "<unnamed>"), ns],
  )
}

deny contains msg if {
  loc := input.spec.location
  loc in _banned_regions
  msg := sprintf(
    "%s/%s renders placeholder spec.location %q",
    [object.get(input, "kind", "<unknown>"), object.get(object.get(input, "metadata", {}), "name", "<unnamed>"), loc],
  )
}

deny contains msg if {
  walk(input, [path, env_entry])
  is_object(env_entry)
  some i
  path[i] == "env"
  env_entry.name in _project_env_names
  is_string(env_entry.value)
  env_entry.value in _banned_namespaces
  msg := sprintf(
    "%s/%s sets env %s to placeholder project/namespace %q",
    [object.get(input, "kind", "<unknown>"), object.get(object.get(input, "metadata", {}), "name", "<unnamed>"), env_entry.name, env_entry.value],
  )
}

deny contains msg if {
  walk(input, [path, env_entry])
  is_object(env_entry)
  some i
  path[i] == "env"
  env_entry.name in _region_env_names
  is_string(env_entry.value)
  env_entry.value in _banned_regions
  msg := sprintf(
    "%s/%s sets env %s to placeholder zone/region %q",
    [object.get(input, "kind", "<unknown>"), object.get(object.get(input, "metadata", {}), "name", "<unnamed>"), env_entry.name, env_entry.value],
  )
}
