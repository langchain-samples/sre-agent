---
name: pending-unschedulable
description: "Investigate Pending pods and FailedScheduling events."
---

# Pending unschedulable

1. Check `PodScheduled`, warning events, node health and allocatable capacity, pod requests, quota, PVC binding, affinity and tolerations.
2. Distinguish insufficient capacity from hard placement constraints and storage topology. Check if the problem is node-wide or affects one workload.
3. Recommend the least disruptive capacity or placement change. Verify pods schedule and become Ready, not merely Running.
