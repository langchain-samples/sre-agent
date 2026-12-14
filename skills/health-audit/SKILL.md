---
name: health-audit
description: "Run a scoped Kubernetes health audit, prioritize findings, and format a Slack-ready report."
---

# Health audit

1. Confirm scope and use `write_todos` when useful. Start with `get_cluster_summary` only for cluster-wide audits; for a scoped audit start with the corresponding scoped read.
2. Delegate relevant independent checks in parallel using `task`: pod-inspector (pods), scaling-analyzer (HPA/capacity), performance-analyzer (right-sizing), log-analyzer (error patterns), security-auditor (RBAC/pod security/policies/images), reliability-auditor (PDB/probes/endpoints/replicas), job-inspector (Jobs/CronJobs), config-auditor (limits/PVs/selectors). Avoid redundant fan-out for focused requests.
3. Use returned structured findings and history; consolidate duplicate fingerprints. Missing evidence or an unavailable tool is not a clean result. Absence in a scoped audit does not prove resolution elsewhere.
4. CRITICAL: must fix immediately (down, CrashLoopBackOff, OOM kills, NotReady node with impact, zero ready endpoints, dangerous privileges). WARNING: fix soon (failed Jobs, saturation, missing probes/PDB, latest tags, policy gaps). INFO: optimization (right-sizing, orphaned PVs, intentionally suspended jobs). OK: verified all clear.
5. Use these headings on their own lines, omitting empty sections. Use single asterisks for Slack emphasis:

   [CRITICAL]
   • *item name* — explanation
   [WARNING]
   • *item name* — explanation
   [INFO]
   • *item name* — explanation
   Recommended actions:
   1. action

6. If the run calls for Slack notification and the tool is available, send significant findings and the final summary. Match notification severity to the rubric.
