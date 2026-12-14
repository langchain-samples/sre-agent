# Five-minute demo

A local kind cluster with two workloads in `demo-shop`:

- `checkout` crashes on start because `APP_CONFIG` is not set (exit code 42).
- `web` is healthy with one replica.

The bot runs with its real RBAC: the cluster-wide reader, which cannot read
Secrets, and a writer role bound only in `demo-shop`.

## Run it

Requirements: Docker, kind, kubectl, and an `ANTHROPIC_API_KEY` (or OpenAI
key) in `.env`. The defaults use Claude Sonnet for the orchestrator and Haiku
for the specialists.

```bash
make demo        # create the cluster, workloads, RBAC and scoped kubeconfig (~30 s)
make demo-run    # guided walkthrough; press Enter to send each prompt
make demo-down   # delete the cluster
```

`make demo-run DEMO_ARGS=--auto` runs without prompts and answers the first
approval with reject and the second with approve. A full run takes several
minutes, most of it model time.

## What it shows

1. **Read-only diagnosis.** The bot finds the `CrashLoopBackOff`, reads the
   logs, and names the missing `APP_CONFIG`. It changes nothing.
2. **A proposed change, rejected.** Asked to scale `web` to 2, the bot pauses
   with an approval card: the policy tier, the number of approvals required,
   the Kubernetes server dry-run diff, and the rollback. Reject it, and
   `web` stays at 1.
3. **The same change, approved.** Approve a fresh proposal and `web` goes from
   1 to 2. The executor then checks the rollout.
4. **A change outside its scope.** Asked to scale CoreDNS in `kube-system`,
   the bot's policy refuses before any approval prompt or Kubernetes call.

Scaling `web` does not fix `checkout`. The demo keeps diagnosis and the write
path separate on purpose: the fix for a missing setting is a config change
that its owner should make.

## What it does not show

The terminal stands in for the approver. In a deployment, approvals come
through Slack or the authenticated API, which record each approver and can
require more than one (production needs two by default). The CLI refuses any
change that needs a quorum.

Model output varies between runs. Rehearse it, and keep a recording of a good
run as a fallback.
