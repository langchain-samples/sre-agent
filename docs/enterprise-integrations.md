# Enterprise SRE integrations

The scheduler can tie findings to recent changes, SLOs, and their owners instead of posting one cluster-wide list. Alert sources can also ask the agent to investigate a specific workload. The integrations do not require live services to test: `python -m pytest tests/test_alert_webhooks.py tests/test_enterprise_integrations.py -q` uses fixtures and HTTP fakes.

### Alert-triggered investigation

| Route | Auth setting | Incoming format |
| --- | --- | --- |
| `POST /webhooks/alertmanager` | `ALERTMANAGER_WEBHOOK_SECRET`, sent as `Authorization: Bearer …` | Alertmanager v4: `alerts[]` with `labels`, `startsAt`, `status`, and `fingerprint` |
| `POST /webhooks/datadog` | `DATADOG_WEBHOOK_SECRET`, sent as `Authorization: Bearer …` in a custom webhook header | Configure `alert_cycle_key`, `alert_transition`, `date`, `tags`, `priority`, and `link` from `$ALERT_CYCLE_KEY`, `$ALERT_TRANSITION`, `$DATE`, `$TAGS`, `$ALERT_PRIORITY`, and `$LINK` |
| `POST /webhooks/pagerduty` | `PAGERDUTY_WEBHOOK_SECRET`, the raw-body HMAC-SHA256 secret for `X-PagerDuty-Signature: v1=…` | Webhooks v3: `event.event_type`, `event.occurred_at`, and `event.data`; explicit scope in `event.data.custom_details` when available |

Routes fail closed when unset. `ALLOW_UNSIGNED_ALERT_WEBHOOKS=true` is for loopback testing without an ingress or reverse proxy; never enable it in production. Configure known namespace/workload labels (Datadog supports `kube_namespace` and `kube_deployment`). A payload with no valid namespace opens a Slack alert thread if enabled, but does not invoke the agent. Standard PagerDuty generic incident webhooks may lack Kubernetes custom details. Set `PAGERDUTY_SCOPE_MAP='{"PSERVICE":{"namespace":"shop","workload":"storefront"}}'` to supply authoritative scope by PagerDuty service ID; do not infer it from the incident title.

The receiver accepts a bounded batch, opens an investigation for a new firing fingerprint, and uses the same Slack thread for the result and closure. Renotifications do not start another run. The prompt receives the active window (up to one hour) and equal-duration windows shifted by one hour and one day, not arbitrary annotations, titles, or external links. Runs use `trigger=alert` metadata and cannot be resumed through the webhook if interrupted. Namespace/workload constrain the investigation request; they are not a substitute for Kubernetes RBAC or isolation at the ingress. Use distinct secrets and a scoped service account for each cluster.

**Try it:** Run the API locally with an agent and Slack stub or a dev model, and set `ALERTMANAGER_WEBHOOK_SECRET=local-fixture` before starting it. Send the same request twice, then change both statuses to `resolved` and resend. Expect `202` with `{"accepted":1}`, then `{"accepted":0}` for the duplicate and the resolution. Without the header expect `401`.

```sh
curl -i -X POST http://127.0.0.1:8080/webhooks/alertmanager \
  -H 'Authorization: Bearer local-fixture' -H 'Content-Type: application/json' \
  -d '{"version":"4","status":"firing","alerts":[{"status":"firing","fingerprint":"demo-1","startsAt":"2026-01-01T00:00:00Z","labels":{"namespace":"shop","workload":"storefront","severity":"critical"}}]}'
```

**Production lesson:** Authenticate before enqueueing model work, and dedupe before spending tokens. The queue, dedupe cache, and Slack thread associations are process-local and not crash-safe. Use one API worker per ingest stream for consistent dedupe; for multi-replica or guaranteed delivery, use a shared durable queue and fingerprint/thread store.

### What changed

Call `what_changed(namespace="shop", workload="storefront", since_minutes=60)`. It orders bounded evidence by timestamp, marks the strongest candidate, and labels incomplete sources. Deployment-owned ReplicaSets provide revisions, Events provide symptom timing, and Helm provides revision history. The tool looks for Argo CD Applications and Flux Kustomizations/HelmReleases in the target namespace; it does not enumerate a remote GitOps control-plane namespace. A current `resourceVersion` is an opaque version, not a clock; timestamps come from object creation and managed-field snapshots. These signals do not replace an audit history.

The metadata reader negotiates `PartialObjectMetadataList` for referenced ConfigMaps/Secrets and does not fall back to objects containing `.data`. Do not grant general Secret access solely to remove a partial-evidence warning: Kubernetes RBAC doesn't distinguish metadata-only and full-object `list` permissions. Helm history also needs access to its configured release backend, which can be Secret-backed; only history metadata is rendered. Optional GitHub deployments require `GITHUB_TOKEN` with Deployments read access and `GITHUB_REPO_MAP='{"shop/storefront":"example/storefront"}'`. A GitHub deployment record means creation was requested, not that it succeeded.

**Try it:** Compare one deployment's revision timestamps against a referenced config object's managed-field timestamps. Run `pytest tests/test_enterprise_integrations.py -k 'metadata or what_changed or github'` to check content negotiation, chronology, and exact repo selection.

**Production lesson:** Highlight a candidate change, not a verdict. Missing RBAC, an absent CRD, and no observed changes mean different things.

### Prometheus and SLO burn rate

Set `PROMETHEUS_URL` to a read-only Prometheus endpoint and, if required, `PROMETHEUS_TOKEN` to a bearer token. `prom_query(promql, minutes, end_at="")` caps the range at one day and chooses a step based on that range. Pass `end_at` as ISO-8601 to compare an earlier window. Set `SLO_CONFIG_PATH` to a copy of [`slo.example.yaml`](../slo.example.yaml) with your own services, objective, namespace, and PromQL. Queries must produce one finite error ratio for a given `{window}`. Empty or nonfinite samples are missing evidence, not a healthy SLO.

The 30-day policy uses both windows in each pair: 14.4× over 1h/5m or 6× over 6h/30m yields a critical finding; 1× over 3d/6h yields a warning. Scheduled checks evaluate the first eight definitions and include the evidence in the snapshot while preserving the deterministic finding. See the [SRE Workbook](https://sre.google/workbook/alerting-on-slos/#6-multiwindow-multi-burn-rate-alerts).

**Try it:** Run `prom_query("up", 30)` and `slo_burn_rate("storefront")`. The unit tests exercise short-window recovery, insufficient data, and deterministic promotion to critical on the scheduled path.

**Production lesson:** An old spike can still breach a long window after recovery. Checking the short window as well avoids paging for a burn that has already stopped.

### Incident lifecycle and postmortems

Set `INCIDENT_PROVIDER=incident_io` with `INCIDENT_IO_API_KEY`, optional `INCIDENT_IO_SEVERITY_ID`, and `INCIDENT_IO_RESOLVED_STATUS_ID` for the resolve client operation. The account must allow creation of private incidents and viewing/updating incidents as needed. For `INCIDENT_PROVIDER=pagerduty`, configure `PAGERDUTY_API_TOKEN`, `PAGERDUTY_SERVICE_ID`, and `PAGERDUTY_FROM_EMAIL`. Use a sandbox service when testing: a real declaration can page responders. HTTP requests time out; on a failed declaration response, check the provider before retrying.

Register `declare_incident` only on `change-executor` with `INCIDENT_INTERRUPT_ON`. The provider clients can append entries and resolve, but these operations are not exposed to the model and are not triggered automatically by an alert closure. Provide a finding fingerprint when declaring to associate later new or escalated findings and render a link in Slack. `draft_postmortem(provider:id)` merges provider updates/notes with local finding chronology, recent HITL entries scoped to the declaration session, and matching resolution memory. It does not publish or assert root cause. Provider notes are bounded to the first page; the local association and finding timeline are in memory, so after restart the draft may only have provider notes. Approval history itself is in the existing audit database when configured.

**Try it:** Run `pytest tests/test_enterprise_integrations.py -k 'provider or declared_incident'`. The fake providers check request contracts and prove unrelated audit sessions are excluded. Test a real declaration only with approved credentials and a non-paging destination.

**Production lesson:** Incident creation is a write, even though it doesn't change Kubernetes. Gate it like a rollout. Preserve audit evidence separately from the narrative.

### Cluster identity, team routing, and noise control

Set `CLUSTER_NAME` uniquely on each deployment. `default` and unset use the original fingerprint encoding so historical default-cluster rows still match; other clusters get a prefix and cannot resolve one another's findings. Prefer a database per cluster for independent digest cadence, audit correlation, and access isolation; fingerprint partitioning alone does not partition the existing global check counter or audit table.

Set `TEAM_ROUTING_PATH` to a YAML file. Workload `team`, `app.kubernetes.io/part-of`, or `owner` metadata takes precedence over the namespace map. Unmapped findings go to `SLACK_CHANNEL`. Team digests use summaries built from each channel's findings rather than the model's global summary. Resolved notifications use ownership from the current snapshot when available; deleted workloads fall back to the namespace team.

```yaml
namespaces:
  shop: storefront
teams:
  storefront: C0123456789
```

Set `MONITOR_SILENCES_PATH` for expiring maintenance windows. `match` supports globs over `namespace`, `kind`, `resource_name`, `reason`, and `severity`; `starts_at` is optional and `expires_at` is required. Silences suppress delivery, not tracking. At expiry still-active findings can reappear in a digest or if escalated; they do not become new solely because a window ended. Grouping uses actual workload/controller, affected node, failing registry, or PVC references at display time. Child fingerprints remain independent for acking and resolution.

```yaml
silences:
  - match: {namespace: shop, reason: 'ImagePull*'}
    starts_at: '2027-01-01T00:00:00Z'
    expires_at: '2027-01-01T01:00:00Z'
```

**Try it:** Route two fixture workloads to different channels and check that neither digest leaks the other team's findings or the global summary. The unit tests cover legacy fingerprint matching, cross-cluster isolation, routing, grouping, and silence expiry.

**Production lesson:** Group delivery, not identity. If you store the grouped item as the incident record, regrouping can make a live failure look resolved.

### Capacity, certificate, and API forecasts

Set `FORECAST_ENABLED=true`. PVC fill estimates use regression over kubelet-used bytes and current capacity from Prometheus. With no usable Prometheus series, Postgres remembers the prior kubelet-summary sample per PVC and cluster. The fallback needs a writable database, two usable snapshots at least one minute apart, and unchanged capacity. The node check compares metrics-server usage with allocatable CPU/memory. It reports point-in-time headroom rather than predicting aggregate cluster capacity.

Certificate expiry is read from cert-manager `Certificate.status.notAfter`. We don't read TLS Secrets, including `tls.crt` or `tls.key`, so clusters without cert-manager need a public certificate inventory from another source. API discovery checks a small table of removals. A served legacy resource is exposure, not proof that a workload still uses it; use API server metrics or audit data to confirm client traffic.

**Try it:** Load the unit fixture with a PVC growing by 20 bytes/hour and 50 bytes free: it reports a 2.5-hour ETA. Exercise a scoped certificate read with `check_certificate_expiry("shop")`; check the running scheduler's forecast evidence on a test cluster.

**Production lesson:** Forecasting is decision support, not a trigger to resize a volume or rotate a key. Sparse data, resizes, and sudden traffic changes invalidate simple extrapolation.
