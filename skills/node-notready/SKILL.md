---
name: node-notready
description: "Investigate Node NotReady, node pressure, or workloads impacted by a node."
---

# Node notready

1. Check node conditions (Ready, pressure, network) and recent events; identify affected workload replicas and their availability.
2. Determine if failures are local to one node, common to a pool, or cluster-wide; check recent changes before inferring cause.
3. Escalate probable kubelet/network/host failures. Do not drain, cordon, or delete anything directly. Verify Ready recovery and replica redistribution after approved remediation.
