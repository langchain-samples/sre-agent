# Govern Kubernetes changes before and after execution

The base deployment can inspect the cluster but cannot write to it. To enable a write, grant the service account narrowly scoped Kubernetes permissions and configure the agent policy and approvers. A proposed mutation must pass policy and a Kubernetes server-side dry-run before anyone can approve it. The write path checks again immediately before execution. Deployment fixes can then earn autonomy from independently verified outcomes instead of from approval counts.

## Upgrade and configure

1. **Remove the old cluster-wide writer binding when upgrading.** `kubectl apply -k k8s/` does not prune objects removed from Kustomize. Explicitly remove the old `sre-agent-writer` **ClusterRoleBinding** and obsolete **ClusterRole** after confirming they belong to this agent. The new base intentionally has no write grants.
2. **Grant namespaced access.** From the repository root, render and review scoped `Role` and `RoleBinding` manifests. The target namespaces must already exist. Set the same `WRITE_NAMESPACES` in the bot environment. Remove old generated bindings when taking a namespace out of scope; rendering the new list does not prune them.

   ```bash
   WRITE_NAMESPACES=shop-dev,shop-prod python k8s/render-writer-rbac.py > writer-rbac.yaml
   kubectl apply --dry-run=server -f writer-rbac.yaml
   kubectl apply -f writer-rbac.yaml
   ```

   The reader has no Secret permissions, including metadata. Secret-key env injection into the bot does not require the bot service account to read Secrets. Helm's default Secrets storage and unlisted custom resource reads may no longer work. Grant specific extra read resources only where needed. There is no default grant for custom resource writes, arbitrary resource deletion, or Helm writes. Kubernetes RBAC cannot constrain workload patch fields; use restricted workload identities, Pod Security and Kubernetes admission policies in every writable namespace. Do not grant writer access to namespaces where creating or patching a workload could expose privileged service accounts or sensitive mounts.
3. **Configure approvals.** The base app reads an optional `sre-agent-governance` Secret in `sre-agent` as environment variables. Use a deployment-managed Secret; do not commit credentials. Set `SLACK_APPROVER_IDS` to a comma-separated Slack user ID allowlist. Empty **denies** Slack decisions unless `ALLOW_ANY_SLACK_APPROVER=true`; the application logs a warning for that insecure opt-in. Slack acknowledgments do not authorize writes. On-call schedule lookup is not implemented.
4. **Configure web authentication** if using web approvals. Set `API_APPROVER_TOKENS` to a JSON map from random bearer token to a unique stable approver identity, or publish access tokens from `OIDC_ISSUER` for an `OIDC_AUDIENCE` reserved for your authorized approvers. The app verifies the signature with the issuer's JWKS, issuer, audience, expiration, and subject. Set `OIDC_JWKS_URL` to override discovery. Use TLS at ingress. Identity prefixes are `slack:<user ID>` and `oidc:<sub>`; static token identities are configured by you. Production quorum defaults to a single identity realm per proposal. Use `APPROVER_IDENTITY_ALIASES` to explicitly map identities into the same stable human identity space before mixing providers. Never issue one shared token per team. The authenticated principal is recorded in the audit trail.
5. **Mount policy and durable state.** Set `POLICY_PATH` to a mounted copy of `policy.example.yaml`, and set `DATABASE_URL` for Postgres. If no policy file is configured, only the default safe tool set is allowed and every unclassified, allowed namespace is treated as production. The protected namespaces and `kube-*`, `sre-agent`, and `PROTECTED_NAMESPACES` cannot be targeted. UTC-offset date ranges freeze a set of namespaces, or all namespaces when none are listed. Changes to the policy are rechecked before each write. Without Postgres, web and Slack writes and autonomy are unavailable. CLI approval does not attest a durable quorum; use the authenticated service to perform mutations. Old approval cards cannot authorize changes without re-proposing them.

Node cordon is separately opt-in: grant `k8s/clusterrole-cordon.yaml` and `k8s/clusterrolebinding-cordon.yaml` deliberately, set `ALLOW_NODE_CORDON=true`, and enable the specific node tools in policy. Node changes use production quorum. Disable/remove those grants if not needed.

## Review and verify a change

The card names the affected tier, `dry_run="All"` diff, required approvals, and rollback plan. Large diffs are clipped, and common sensitive payload fields are redacted. Kubernetes approval covers the exact proposed inputs. Production requires at least two distinct people; re-clicking or editing resets neither identity counting rules nor the production minimum. Editing one action generates a **new** preview and proposal ID and discards the old votes. Drift or a new freeze at execution time denies the action. Patches carry a resource-version precondition; deletes include UID and resource-version preconditions. Bulk writes are preflighted as a batch but Kubernetes does not provide a transaction across the individual objects. A mid-batch failure can leave a partial result.

`/api/approve`, `/api/reject`, `/api/edit`, and `/api/audit` require an approver bearer token. Include the current `proposal_id` from `/api/sessions/{session_id}` in decision requests. Use Slack or an authenticated API client; the existing bundled chat page does not collect bearer credentials or submit proposal IDs for approvals. Protect the unauthenticated read/chat routes with your deployment's access proxy.

```bash
# Read the active proposal_id first, then submit it with the current session ID.
curl -fsS https://sre.example/api/approve \
  -H "Authorization: Bearer $APPROVER_TOKEN" -H 'Content-Type: application/json' \
  --data "{\"session_id\":\"$SESSION_ID\",\"proposal_id\":\"$PROPOSAL_ID\"}"
```

The in-process asyncio watcher checks supported Deployment rollouts for controller generation and replica convergence, owned pod readiness, and stable restart counts. It checks a supported original signal (for example, `NotReady`, `CrashLoopBackOff`, or `OOMKilled`) when exactly one open matching finding is observed before the write. It posts the outcome in Slack and offers a fresh human-reviewed rollback when one is supported. Other writes are explicitly reported as unverified; a passing rollout without an original finding does not train autonomy. `VERIFY_WINDOW_MINUTES` defaults to 10. Deep Agents `AsyncSubAgent` requires Agent Server; this repo runs a local graph in FastAPI, so the watcher is an in-process task, not a durable background job. Restarting the bot can interrupt verification.

## Earn autonomy and measure outcomes

- `AUTONOMY_MODE=off` is the default. `suggest` marks an eligible correction but still requests approval. `auto` can skip approval only for a deployment restart or bounded nonzero deployment scale in an explicitly auto-enabled dev or staging tier, after policy, freeze, live dry-run, and verification-history checks pass.
- Expect `AUTONOMY_MIN_CONFIRMATIONS` distinct independently verified **human-approved** episodes (default 3) for the same exact fingerprint, tool, and arguments. Correlation alone and successful auto-remediations do not count toward this threshold.
- Auto is limited to proposals in Slack sessions started by a named allowlisted user, with durable state, Bolt and Slack notifications configured. It does not enable unauthenticated chat or automatic action directly from arbitrary alerts. Each qualifying finding episode can claim one automatic action. A failed automatic verification disables future automatic attempts for the fingerprint. An unfinished claim also suppresses new automatic attempts until investigated. Review an automatic action's notification to approve its rollback; restarting a deployment cannot resurrect the pods that were already terminated.
- `/api/metrics/sre` (authenticated) and `/metrics` (Prometheus, protect with your scrape network) report aggregate MTTA, MTTR, approval and rejection rates, automatic resolution rate, inferred false-positive rate, and verification success rate. MTTA is first seen to earliest acknowledgment or correlated approval; MTTR uses the monitor's observed resolution time. The false-positive signal marks episodes acked as noise or resolved within one monitoring interval with no recorded approval or verification, not a ground-truth label. Finding rates use the database's current/recent finding episode rows, not lifetime incident analytics.
- Set `AUDIT_WEBHOOK_URL` to an HTTPS receiver accepting one JSONL decision per POST. Local Postgres keeps approver identity, approved arguments, and rollback metadata; off-cluster exports omit opaque arguments and rollback payloads. Delivery is asynchronous, bounded, best-effort, and not retried. Failures or drops increment `/health.audit_export_failures` and `sre_audit_export_failures_total`.

## Test the safety boundaries

Run `python -m pytest tests -q`. Set `TEST_DATABASE_URL` to a disposable Postgres database to include durable quorum, restart-safe claims, and verification-history tests. Against a disposable kind cluster, create the `sre-agent` namespace if missing and run `kubectl apply --dry-run=server -k k8s/`. Use a separate test namespace and disposable Deployment for a scale test: check that preview leaves its replica count unchanged, then authorize the same arguments and observe readiness at the new count. Do not test mutations against production workloads.

**Production lesson:** Approval is not proof of safety or success. Keep RBAC, policy, authenticated approval, exact write validation, and independent verification as separate controls. Automate only what the system can identify, bound, and verify.
