---
name: pvc-filling
description: "Investigate persistent storage running low or unexpected PVC usage."
---

# Pvc filling

1. Identify namespace, claim, StorageClass, owning workload and capacity. Distinguish PVC allocated capacity from filesystem usage; use trusted volume metrics when available.
2. Confirm growth rate, free space, and reclaim policy. Check volume expansion support before proposing a size change.
3. Prefer reversible cleanup by the owner or supported expansion over deletion. Verify mounted filesystem size and subsequent usage trends.
