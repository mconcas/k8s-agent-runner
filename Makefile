PYTHON ?= ./.venv/bin/python
NS ?= agent-workspace
SA := system:serviceaccount:$(NS):agent-runner
TASK ?= list the files in /etc and report how many there are

.PHONY: venv ns stage1 stage2 stage3 stage4 rbac-check netpol netpol-check clean

venv:
	python3 -m venv .venv
	./.venv/bin/pip install -r requirements.txt

ns:
	kubectl apply -f manifests/namespace.yaml

stage1: ns
	$(PYTHON) stage1_job/spawn.py

stage2: ns
	$(PYTHON) stage2_logs/run_and_collect.py

stage3: ns
	kubectl apply -f stage3_rbac/rbac.yaml
	@$(MAKE) --no-print-directory rbac-check

# Asserts the granted verbs and, more importantly, the denied ones.
rbac-check:
	@if kubectl auth can-i create jobs -n $(NS) --as=$(SA) --quiet; then echo "  allow   create jobs"; else echo "  MISSING create jobs"; exit 1; fi
	@if kubectl auth can-i delete jobs -n $(NS) --as=$(SA) --quiet; then echo "  allow   delete jobs"; else echo "  MISSING delete jobs"; exit 1; fi
	@if kubectl auth can-i get pods/log -n $(NS) --as=$(SA) --quiet; then echo "  allow   get pods/log"; else echo "  MISSING get pods/log"; exit 1; fi
	@if kubectl auth can-i get secrets -n $(NS) --as=$(SA) --quiet; then echo "  LEAK    get secrets"; exit 1; else echo "  deny    get secrets"; fi
	@if kubectl auth can-i create pods/exec -n $(NS) --as=$(SA) --quiet; then echo "  LEAK    create pods/exec"; exit 1; else echo "  deny    create pods/exec"; fi
	@if kubectl auth can-i create jobs -n default --as=$(SA) --quiet; then echo "  LEAK    create jobs in default"; exit 1; else echo "  deny    create jobs in default"; fi
	@if kubectl auth can-i list nodes --as=$(SA) --quiet 2>/dev/null; then echo "  LEAK    list nodes"; exit 1; else echo "  deny    list nodes (cluster scope)"; fi

stage4: ns
	$(PYTHON) stage4_agent/loop.py "$(TASK)"

netpol:
	kubectl apply -f manifests/networkpolicy.yaml

netpol-check:
	$(PYTHON) scripts/netpol_check.py

clean:
	kubectl delete jobs --all -n $(NS)
