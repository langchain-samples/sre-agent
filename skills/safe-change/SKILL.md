---
name: safe-change
description: "Plan, approve, execute, and verify a bounded Kubernetes change safely."
---

# Safe change

1. Scope the exact resource/namespace and requested change. Read before state, explain impact, success checks and rollback. Check whether the workload is operator-managed and change the source of truth. Check capacity before scaling up; prefer a rollout restart to pod deletion.
2. Before proposing, the orchestrator checks resolution memory if available. Share any reuse evidence and its confidence. A known fix never bypasses approval.
3. The orchestrator delegates only after explicit confirmation. Only change-executor may invoke cluster writes, and every write pauses for separate human approval. Do not retry rejected, denied, or failed actions automatically. Do not route around disabled tools.
4. Use one bounded bulk call for explicitly approved targets where appropriate. Never grow scope beyond the plan or add extra targets. Avoid bulk deletion where related impact is uncertain.
5. After an approved write, verify both resource state and symptom recovery. Applying a patch alone is not verification. Report before/after evidence, residual risks and rollback option. Notify only where appropriate.
