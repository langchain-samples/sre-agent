---
name: failed-cronjob
description: "Diagnose failed, missed, or suspended Jobs and CronJobs."
---

# Failed cronjob

1. Read CronJob schedule, suspend flag, concurrency policy and last run; identify the latest Jobs and their pods.
2. Check Job status, deadline/backoff and failed pod events/logs. Separate the workload failure from a schedule, quota or controller issue.
3. Check for duplicates and side effects before recommending rerun. Verify the next expected successful run.
