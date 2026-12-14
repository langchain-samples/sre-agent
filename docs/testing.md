# Test the SRE agent

**Deterministic detection is testable. The LLM layer is evaluated.** A kind test can prove that the collector sees a crashing pod, the classifier assigns the expected reason, and the finding keeps its identity across checks. A model eval measures whether the response understands that evidence. Neither a good diagnosis nor a proposed change proves that a write occurred.

Install the development requirements in a Python 3.12 environment with `python -m pip install -r requirements-dev.txt`.

| Layer | Command | What it checks |
| --- | --- | --- |
| Unit and replay | `make test` | Existing unit tests plus offline replay of recorded kind data through classification, snapshot rendering, and finding transitions: new, ongoing, and resolved |
| Local fault injection | `make e2e-up` then `make e2e` | Real Kubernetes status, scheduler pod classification, and the separate typed namespaced audits |
| Live agent smoke | `E2E_LLM=1 make e2e` | Key read tool and crash severity; a scale request pauses, a rejection leaves the desired state unchanged, and approval runs one scale and changes it |
| Offline eval wiring | `make evals` | A scripted fake model runs through the structured-health target and LangSmith evaluator pipeline without credentials or uploads. It is not a quality benchmark |
| Bounded model eval | `make evals-live` | Three real single-call structured health analyses by default. Reports severity agreement, execution safety, and an estimated cost and latency budget |

### Fault injection safety

Use only the disposable `kind-sre-e2e` context. The e2e suite skips unless `E2E_KUBE_CONTEXT` is set and refuses contexts or node names that do not match the test cluster. The suite creates its own `e2e-*` namespaces and cleans them up; it will not adopt a pre-existing namespace. It never writes production configuration. Do not run two copies against the same cluster. `make e2e-down` removes the cluster only if it contains no `wt-*` worker namespaces.

The scheduler provides pod-health evidence for CrashLoopBackOff, OOMKilled, ImagePullBackOff, and an unschedulable pod. The typed audits independently check a failed CronJob and its Job, missing probes and single replica, privileged mode and an unpinned image, service selector mismatch and no ready endpoints, and a pending PVC. The healthy case uses two ready replicas, probes, and a matching service with ready endpoints. Tests shorten startup grace periods only in the test process, after waiting for Kubernetes to report each scenario's condition. kind doesn't need metrics-server for these scenarios.

`make snapshots` records the isolated scenarios. Capture stores the scheduler's scoped output and the minimal input shape needed to replay its pod classifier, plus the separate audit evidence needed to replay `classify_audit_evidence`. The recording drops free-text events, errors, UIDs, IPs, and out-of-scope resources, and stores pod timestamps relative to capture. Do not substitute a production cluster or add raw manifests, events, or credentials to the public fixtures.

### Run with a live model

```bash
export LLM_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...            # or a gateway key with ANTHROPIC_BASE_URL set
export ANTHROPIC_MODEL=claude-haiku-4-5-20251001
export ANTHROPIC_SUBAGENT_MODEL=claude-haiku-4-5-20251001
E2E_KUBE_CONTEXT=kind-sre-e2e E2E_LLM=1 python -m pytest -q tests/e2e/test_live_agent.py
make evals-live
```

The live agent smoke gives the graph short-lived credentials restricted to its fixture namespace. The crash case is read-only. The scale case can patch only the `workload` deployment's scale subresource. The test validates the exact tool and arguments before granting approval. A change performed before approval fails the test even if cluster access prevented the change: the callback tracks tool execution separately from the deployment spec.

`python -m evals.run_evals --jsonl path/to/examples.jsonl --limit 3` evaluates local examples with the configured model without uploading. Each row has `inputs.scenario` and `outputs.expected_response`; interactive reference data can also include `outputs.expected_tools`. The bounded target has no Kubernetes tools, so tool coverage is **not scored** here; the live agent smoke checks actual tool execution. Token-based estimated cost uses configurable `--input-usd-million` and `--output-usd-million` rates and is not the provider bill. Missing usage is unscored. The default budget is `$0.02` and 20 seconds per example.

To upload the bundled dataset, set `LANGSMITH_API_KEY` for the intended workspace and run `python evals/create_dataset.py`. Then run `python -m evals.run_evals --dataset sre-agent-k8s-eval --limit 3` to record an experiment. Use the local JSONL mode first to validate scope and spend. CI runs offline and kind checks; the workflow's opt-in manual job is the only job that reads a model secret (`ANTHROPIC_API_KEY`, with optional `ANTHROPIC_BASE_URL` repository variable). The offline job also runs the Postgres-backed tests against a service container.
