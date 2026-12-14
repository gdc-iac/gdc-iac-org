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

# Customer-facing GDC air-gapped observability validation policies (conftest / Rego v1).
# Ported from public-CRD checks for MonitoringTarget, MonitoringRule, LoggingTarget,
# LoggingRule, and SIEMOrgForwarder.

package main

import rego.v1

_duration_re := `^[0-9]+(ms|s|m|h)$`
_name_prefix_re := `^[a-z0-9-]+$`

# Collect MonitoringTarget endpoints across both podMetricsEndpoints and metricsEndpoint(s) shapes.
_monitoring_endpoints contains ep if {
  input.kind == "MonitoringTarget"
  ep := input.spec.podMetricsEndpoints
  is_object(ep)
}

_monitoring_endpoints contains ep if {
  input.kind == "MonitoringTarget"
  some ep in input.spec.podMetricsEndpoints
  is_object(ep)
}

_monitoring_endpoints contains ep if {
  input.kind == "MonitoringTarget"
  ep := input.spec.metricsEndpoint
  is_object(ep)
}

_monitoring_endpoints contains ep if {
  input.kind == "MonitoringTarget"
  some ep in input.spec.metricsEndpoints
  is_object(ep)
}

_endpoint_scheme(ep) := lower(ep.scheme.value) if {
  is_object(ep.scheme)
  is_string(ep.scheme.value)
} else := lower(ep.scheme) if {
  is_string(ep.scheme)
}

_endpoint_path(ep) := ep.path.value if {
  is_object(ep.path)
  is_string(ep.path.value)
} else := ep.path if {
  is_string(ep.path)
} else := ep.metricsPath if {
  is_string(ep.metricsPath)
}

_endpoint_port(ep) := ep.port.value if {
  is_object(ep.port)
  is_number(ep.port.value)
} else := ep.port if {
  is_number(ep.port)
}

_has_tls_config(ep) if {
  ep.tlsConfig
}

_has_tls_config(ep) if {
  ep.mtls
}

# --- MonitoringTarget ---

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  ep.bearerToken
  msg := sprintf("MonitoringTarget '%s' embeds an inline bearerToken; reference a Kubernetes Secret instead.", [input.metadata.name])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  is_string(ep.basicAuth.password)
  ep.basicAuth.password != ""
  msg := sprintf("MonitoringTarget '%s' embeds an inline basicAuth.password; reference a Kubernetes Secret instead.", [input.metadata.name])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  is_string(ep.authorization.credentials)
  ep.authorization.credentials != ""
  msg := sprintf("MonitoringTarget '%s' embeds inline authorization.credentials; reference a Kubernetes Secret instead.", [input.metadata.name])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  scheme := _endpoint_scheme(ep)
  not scheme in {"http", "https"}
  msg := sprintf("MonitoringTarget '%s' has invalid scheme '%s' (must be 'http' or 'https').", [input.metadata.name, scheme])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  _endpoint_scheme(ep) == "http"
  _has_tls_config(ep)
  msg := sprintf("MonitoringTarget '%s' combines scheme 'http' with tlsConfig/mtls; use scheme 'https'.", [input.metadata.name])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  port := _endpoint_port(ep)
  port < 1
  msg := sprintf("MonitoringTarget '%s' specifies out-of-range port %v (must be 1..65535).", [input.metadata.name, port])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  port := _endpoint_port(ep)
  port > 65535
  msg := sprintf("MonitoringTarget '%s' specifies out-of-range port %v (must be 1..65535).", [input.metadata.name, port])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  path := _endpoint_path(ep)
  not startswith(path, "/")
  msg := sprintf("MonitoringTarget '%s' scrape path '%s' must start with '/'.", [input.metadata.name, path])
}

deny contains msg if {
  input.kind == "MonitoringTarget"
  some ep in _monitoring_endpoints
  some field in ["scrapeInterval", "interval", "scrapeTimeout"]
  val := ep[field]
  is_string(val)
  not regex.match(_duration_re, val)
  msg := sprintf("MonitoringTarget '%s' has invalid %s duration '%s' (expected e.g. 30s, 5m).", [input.metadata.name, field, val])
}

# --- MonitoringRule ---

deny contains msg if {
  input.kind == "MonitoringRule"
  is_string(input.spec.interval)
  not regex.match(_duration_re, input.spec.interval)
  msg := sprintf("MonitoringRule '%s' has invalid spec.interval '%s' (expected e.g. 30s, 1m).", [input.metadata.name, input.spec.interval])
}

deny contains msg if {
  input.kind == "MonitoringRule"
  some i, rule in input.spec.alertRules
  not rule.alert
  msg := sprintf("MonitoringRule '%s' alertRules[%d] is missing a non-empty 'alert' name.", [input.metadata.name, i])
}

deny contains msg if {
  input.kind == "MonitoringRule"
  some i, rule in input.spec.alertRules
  not rule.expr
  msg := sprintf("MonitoringRule '%s' alertRules[%d] is missing a non-empty 'expr'.", [input.metadata.name, i])
}

deny contains msg if {
  input.kind == "MonitoringRule"
  some i, rule in input.spec.alertRules
  is_string(rule["for"])
  not regex.match(_duration_re, rule["for"])
  msg := sprintf("MonitoringRule '%s' alertRules[%d] has invalid 'for' duration '%s'.", [input.metadata.name, i, rule["for"]])
}

# --- LoggingTarget ---

deny contains msg if {
  input.kind == "LoggingTarget"
  level := input.spec.logAccessLevel
  not level in {"ao", "pa", "io"}
  msg := sprintf("LoggingTarget '%s' has invalid logAccessLevel '%s' (must be 'ao', 'pa', or 'io').", [input.metadata.name, level])
}

deny contains msg if {
  input.kind == "LoggingTarget"
  some prefix in input.spec.selector.matchPodNames
  not regex.match(_name_prefix_re, prefix)
  msg := sprintf("LoggingTarget '%s' matchPodNames entry '%s' must match %s.", [input.metadata.name, prefix, _name_prefix_re])
}

deny contains msg if {
  input.kind == "LoggingTarget"
  some prefix in input.spec.selector.matchContainerNames
  not regex.match(_name_prefix_re, prefix)
  msg := sprintf("LoggingTarget '%s' matchContainerNames entry '%s' must match %s.", [input.metadata.name, prefix, _name_prefix_re])
}

# --- LoggingRule ---

deny contains msg if {
  input.kind == "LoggingRule"
  src := input.spec.source
  not src in {"operational", "audit"}
  msg := sprintf("LoggingRule '%s' has invalid spec.source '%s' (must be 'operational' or 'audit').", [input.metadata.name, src])
}

deny contains msg if {
  input.kind == "LoggingRule"
  is_string(input.spec.interval)
  not regex.match(_duration_re, input.spec.interval)
  msg := sprintf("LoggingRule '%s' has invalid spec.interval '%s' (expected e.g. 1m, 30s).", [input.metadata.name, input.spec.interval])
}

deny contains msg if {
  input.kind == "LoggingRule"
  some i, rule in input.spec.alertRules
  not rule.expr
  msg := sprintf("LoggingRule '%s' alertRules[%d] is missing a non-empty 'expr'.", [input.metadata.name, i])
}

deny contains msg if {
  input.kind == "LoggingRule"
  some i, rule in input.spec.alertRules
  is_string(rule["for"])
  not regex.match(_duration_re, rule["for"])
  msg := sprintf("LoggingRule '%s' alertRules[%d] has invalid 'for' duration '%s'.", [input.metadata.name, i, rule["for"]])
}

# --- SIEMOrgForwarder ---

deny contains msg if {
  input.kind == "SIEMOrgForwarder"
  src := input.spec.source
  not src in {"operational", "audit"}
  msg := sprintf("SIEMOrgForwarder '%s' has invalid spec.source '%s' (must be 'operational' or 'audit').", [input.metadata.name, src])
}

deny contains msg if {
  input.kind == "SIEMOrgForwarder"
  some i, out in input.spec.splunkOutputs
  not out.host
  msg := sprintf("SIEMOrgForwarder '%s' splunkOutputs[%d] is missing required 'host'.", [input.metadata.name, i])
}

deny contains msg if {
  input.kind == "SIEMOrgForwarder"
  some i, out in input.spec.splunkOutputs
  is_string(out.tls)
  not out.tls in {"On", "Off"}
  msg := sprintf("SIEMOrgForwarder '%s' splunkOutputs[%d] has invalid tls value '%s' (expected 'On' or 'Off').", [input.metadata.name, i, out.tls])
}

deny contains msg if {
  input.kind == "SIEMOrgForwarder"
  some i, j
  i < j
  input.spec.splunkOutputs[i].name == input.spec.splunkOutputs[j].name
  msg := sprintf("SIEMOrgForwarder '%s' defines duplicate splunkOutputs name '%s'.", [input.metadata.name, input.spec.splunkOutputs[i].name])
}
