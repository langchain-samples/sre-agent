---
name: stuck-operator-custom-resource
description: "Diagnose a stuck operator-managed Custom Resource or continuously recreated children."
---

# Stuck operator custom resource

1. Identify the CRD and resource from owner references; inspect its conditions, generation versus observed generation, and related events.
2. Check the operator's health and logs. Determine whether reconciliation fails on validation, dependencies, or ownership.
3. Fix the source of truth, not the repeatedly recreated child. A finalizer or owning-CR delete can cause irreversible data loss; escalate rather than bypassing controls. Verify reconciled status and healthy children after approved work.
