---
name: oomkilled
description: "Diagnose OOMKilled statuses or suspected memory pressure."
---

# Oomkilled

1. Confirm `LastTerminated: OOMKilled` and check the container limit and request. Exit code 137 alone is not proof of OOM.
2. Compare peak/recent memory evidence and workload changes; check node MemoryPressure and eviction events to distinguish a container limit from a node problem.
3. Recommend fixing growth or right-sizing with capacity and alert checks. Verify normal restarts and sustained memory headroom after an approved change.
