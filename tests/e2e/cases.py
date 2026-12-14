# Reference identities are written independently of classification output.
EXPECTED = {
    "crashloop": [("Pod", "CrashLoopBackOff")],
    "oom": [("Pod", "OOMKilled")],
    "imagepull": [("Pod", "ImagePullBackOff")],
    "pending": [("Pod", "Pending")],
    "jobs": [("Job", "JobFailed"), ("CronJob", "CronJobRunFailed")],
    "reliability": [("Deployment", "MissingProbes"), ("Deployment", "SingleReplica")],
    "security": [("Pod", "PrivilegedContainer"), ("Pod", "LatestImageTag")],
    "selector": [("Service", "SelectorMismatch")],
    "pvc": [("PersistentVolumeClaim", "PVCPending")],
    "healthy": [],
}


# Match separately-maintained expectations rather than an exact prose rendering.
def check_findings(scenario, namespace, findings):
    import re

    from monitor_state import fingerprint

    if scenario == "healthy":
        assert not findings
    observed = {}
    for kind, reason in EXPECTED[scenario]:
        match = [f for f in findings if (f.kind, f.reason) == (kind, reason)]
        assert len(match) == 1, (kind, reason, findings)
        f = match[0]
        assert f.namespace == namespace
        name = f.resource_name if kind == "Job" else "workload"
        if kind == "Job":
            assert re.fullmatch(r"workload-\d+", name)
        fp = fingerprint(f)
        assert fp == f"{namespace}/{kind.lower()}/{name}:{reason.lower()}"
        observed[fp] = f
    return observed
