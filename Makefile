PYTHON ?= python
EVAL_ARGS ?=

.PHONY: test e2e-up e2e e2e-down evals evals-live snapshots demo demo-run demo-down

test:
	$(PYTHON) -m pytest -q -m 'not e2e'

e2e-up:
	kind create cluster --name sre-e2e --wait 120s

e2e:
	E2E_KUBE_CONTEXT=kind-sre-e2e $(PYTHON) -m pytest -q -m e2e

e2e-down:
	bash scripts/e2e_down.sh

evals:
	$(PYTHON) -m evals.run_evals --dry-run $(EVAL_ARGS)

evals-live:
	$(PYTHON) -m evals.run_evals --limit 3 $(EVAL_ARGS)

snapshots:
	PYTHON=$(PYTHON) bash scripts/record_snapshots.sh

demo:
	PYTHON=$(PYTHON) bash demo/setup.sh

demo-run:
	$(PYTHON) demo/run.py $(DEMO_ARGS)

demo-down:
	bash demo/down.sh
