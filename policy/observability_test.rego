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

package main

import rego.v1

test_monitoring_target_valid if {
  res := deny with input as {
    "apiVersion": "monitoring.gdc.goog/v1",
    "kind": "MonitoringTarget",
    "metadata": {"name": "app-metrics"},
    "spec": {
      "podMetricsEndpoints": {
        "port": {"value": 9091},
        "path": {"value": "/metrics"},
        "scheme": {"value": "http"},
        "scrapeInterval": "30s",
      },
    },
  }
  count(res) == 0
}

test_monitoring_target_denies_inline_bearer_token if {
  res := deny with input as {
    "apiVersion": "monitoring.gdc.goog/v1",
    "kind": "MonitoringTarget",
    "metadata": {"name": "bad-token"},
    "spec": {
      "metricsEndpoint": {
        "port": 9090,
        "scheme": "https",
        "bearerToken": "secret-plaintext-token",
      },
    },
  }
  count(res) == 1
}

test_monitoring_target_denies_http_with_tls if {
  res := deny with input as {
    "apiVersion": "monitoring.gdc.goog/v1",
    "kind": "MonitoringTarget",
    "metadata": {"name": "bad-tls"},
    "spec": {
      "podMetricsEndpoints": {
        "port": {"value": 9090},
        "scheme": {"value": "http"},
        "tlsConfig": {"insecureSkipVerify": false},
      },
    },
  }
  count(res) == 1
}

test_logging_target_denies_invalid_access_level_and_prefix if {
  res := deny with input as {
    "apiVersion": "logging.gdc.goog/v1",
    "kind": "LoggingTarget",
    "metadata": {"name": "bad-logs"},
    "spec": {
      "logAccessLevel": "admin",
      "selector": {"matchPodNames": ["UPPER_BAD"]},
    },
  }
  count(res) == 2
}

test_logging_rule_valid if {
  res := deny with input as {
    "apiVersion": "logging.gdc.goog/v1",
    "kind": "LoggingRule",
    "metadata": {"name": "ok-log-rule"},
    "spec": {
      "source": "operational",
      "interval": "1m",
      "alertRules": [
        {"alert": "CritEvent", "expr": "count_over_time({app=\"demo\"}[5m]) > 0", "for": "2m"},
      ],
    },
  }
  count(res) == 0
}

test_siem_forwarder_denies_duplicate_output_and_bad_tls if {
  res := deny with input as {
    "apiVersion": "logging.gdc.goog/v1",
    "kind": "SIEMOrgForwarder",
    "metadata": {"name": "bad-siem"},
    "spec": {
      "source": "audit",
      "splunkOutputs": [
        {"name": "primary", "host": "splunk.internal", "tls": "Yes"},
        {"name": "primary", "host": "splunk2.internal", "tls": "On"},
      ],
    },
  }
  count(res) == 2
}
