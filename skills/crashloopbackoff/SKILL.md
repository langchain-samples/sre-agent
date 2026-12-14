---
name: crashloopbackoff
description: "Diagnose repeating Kubernetes container exits or CrashLoopBackOff."
---

# Crashloopbackoff

1. Find the exact pod/container and owning workload; describe it and look at the last terminated state and recent warning events.
2. Read previous-container logs, newest lines first in priority; compare current logs when available.
3. Separate OOM, health probe kills, missing config, and application startup errors; compare the last rollout with a healthy replica.
4. Report the exit reason, evidence, and smallest reversible fix. Restarting alone does not fix a repeatable startup failure.
