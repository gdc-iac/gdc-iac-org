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

package hardcoded_defaults

import rego.v1

test_clean_sentinel_deployment_passes if {
  res := deny with input as {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "demo", "namespace": "ci-tenant-ns"},
    "spec": {
      "template": {
        "spec": {
          "containers": [{
            "name": "app",
            "image": "registry.ci.internal/blueprints/demo:1.0.0",
            "env": [
              {"name": "PROJECT_ID", "value": "ci-tenant-proj"},
              {"name": "S3_REGION", "value": "ci-zone-a"},
            ],
          }],
        },
      },
    },
  }
  count(res) == 0
}

test_denies_hardcoded_lab_fqdn_and_namespace if {
  res := deny with input as {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "demo", "namespace": "test-project"},
    "spec": {
      "template": {
        "spec": {
          "containers": [{
            "name": "app",
            "image": "harbor001-test-project.org-12345.zone1.google.gdch.test/iac/demo:1.0.0",
          }],
        },
      },
    },
  }
  count(res) == 2
}

test_denies_hardcoded_zone_env_and_harbor_gdc_local if {
  res := deny with input as {
    "apiVersion": "apps/v1",
    "kind": "Deployment",
    "metadata": {"name": "demo", "namespace": "ci-ns"},
    "spec": {
      "template": {
        "spec": {
          "containers": [{
            "name": "app",
            "image": "harbor.gdc.local/blueprint-images/app:v1",
            "env": [{"name": "S3_REGION", "value": "zone1"}],
          }],
        },
      },
    },
  }
  count(res) == 2
}

test_allows_loopback_kms_host_aliases if {
  res := deny with input as {
    "apiVersion": "apps/v1",
    "kind": "StatefulSet",
    "metadata": {"name": "vault", "namespace": "ci-vault-ns"},
    "spec": {
      "template": {
        "spec": {
          "hostAliases": [{
            "ip": "127.0.0.1",
            "hostnames": ["cloudkms.googleapis.com", "oauth2.googleapis.com"],
          }],
        },
      },
    },
  }
  count(res) == 0
}
