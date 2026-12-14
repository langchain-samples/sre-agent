---
name: imagepullbackoff
description: "Diagnose ImagePullBackOff, ErrImagePull, or startup blocked by registry access."
---

# Imagepullbackoff

1. Describe the pod and capture exact pull warning, image tag or digest, and container name.
2. Compare the workload spec and last rollout with a working replica. Separate missing image, authorization, timeouts, and unsupported architecture.
3. Check imagePullSecret references and registry reachability without retrieving secret values. Recommend a corrected verified image or a reference/registry fix and verify image pull and readiness.
