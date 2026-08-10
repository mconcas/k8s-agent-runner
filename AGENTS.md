# CLAUDE.md

Context for AI coding sessions in this repo. Read this before touching anything.

## What this project is

A **minimal, hand-built** orchestrator that lets an LLM drive work on a Kubernetes
cluster by spawning **ephemeral Jobs**. The LLM decides *what* to run; Kubernetes
runs it in a throwaway pod; the orchestrator feeds the output back to the LLM.

The LLM lives **outside** the cluster, behind an **OpenAI-compatible endpoint**.
The primary target is a local server (llama.cpp, vLLM, Ollama, LM Studio); a
hosted endpoint is the same code path with a real key. We never host the model
here, and we do not depend on any single vendor's SDK.

The interesting component is the **middleman** between the model and Kubernetes,
not the model and not the cluster.

## What this project is NOT

- **Not a Kubernetes management agent.** The agent does not reconcile the cluster,
  scale deployments, or debug nodes. It uses K8s purely as an *execution substrate*.
  Work targets application-level interfaces (HTTP APIs, CLIs), not the K8s API.
- **Not a production framework.** `kagent` and `Hortator` already do this properly.
  This repo exists so the author *learns the primitives* those tools abstract away.
  **Do not refactor this into a framework wrapper.** If a session is tempted to
  `pip install` an agent framework, that defeats the entire purpose, push back.
- **Not multi-tenant, not HA, not secure by default.** Single namespace, single user.

## The learning constraint (important)

The author is deliberately building this incrementally to learn Kubernetes.
**Stages must be completed and verified in order.** Do not implement stage N+1
while stage N is unverified. Do not "helpfully" scaffold later stages ahead of time.

If asked to jump to the agent loop before log retrieval works, say no and explain why.

## Architecture

```
  ┌──────────────┐   OpenAI-compatible HTTP    ┌──────────┐
  │ Orchestrator │◄───────────────────────────►│   LLM    │
  │  (this repo) │                             │ endpoint │
  └──────┬───────┘                             └──────────┘
         │ K8s API (create Job, read pod logs)
         ▼
  ┌──────────────────────────────────────┐
  │ namespace: agent-workspace           │
  │   Job ──► Pod (runs, prints, dies)   │
  │           TTL cleans up the Job      │
  └──────────────────────────────────────┘
```

The orchestrator is a long-running process. It may run on the cluster (stage 3+)
or on the laptop against the cluster (stages 1-2). Both are valid;
`load_cluster_config()` in `stage1_job/spawn.py` picks whichever applies.

## The hard part

**The feedback loop, not the spawning.** Ephemeral pods die and take their state
with them. `stage2_logs/` is the bridge that makes this an agent rather than a
batch launcher. Treat it as load-bearing architecture, not plumbing.

Three ways to get results out of a dead pod, in order of increasing complexity:
1. **Pod logs**, what we use. Simple, size-limited, lost if the pod is GC'd early.
2. **Shared PVC**, survives the pod, needs volume lifecycle management.
3. **Object storage / queue**, the real answer at scale, out of scope here.

## Non-negotiable constraints

- `Role`, never `ClusterRole`. Namespace-scoped only.
- Start from **zero** RBAC verbs; add one only when something demonstrably breaks.
  Never grant broad permissions "for now."
- No `secrets` access. No `exec` into pods unless a stage explicitly requires it.
- Every Job sets `ttlSecondsAfterFinished`, `activeDeadlineSeconds`,
  `backoffLimit`, and resource limits.
- Every runner pod sets `automountServiceAccountToken: false` and a securityContext
  meeting the `restricted` Pod Security Standard. The namespace enforces it.
- Output returned to the model is capped, and truncation is stated, never silent.
- Everything lives in namespace `agent-workspace`. Never `default`.
- API keys come from env vars, never committed. `.env` is gitignored.

## Known sharp edges

- **NetworkPolicy is not enforced on default Minikube.** The bridge CNI accepts
  the object and ignores it, so `manifests/networkpolicy.yaml` is inert unless
  Minikube was started with `--cni=calico`. `make netpol-check` tests this with a
  real pod instead of assuming. Egress is currently the one boundary that does
  not hold.
- **`read_namespaced_pod_log` returns stringified bytes.** The client's primitive
  deserializer coerces the body with `str()`, yielding the literal text
  `b'hello\n'`. Always read with `_preload_content=False` and decode explicitly.
- **Cold-start latency.** Each ephemeral pod pays image pull + scheduling + startup
  (seconds to tens of seconds). A 20-step agent run feels terrible. This is expected
  at this stage; pre-warmed pod pools are how Hortator solves it. Don't optimize yet.
- **LLM-generated commands are arbitrary code execution** driven by a probabilistic
  model. The namespace boundary, RBAC, and the pod securityContext are the only
  things between a bad completion and a bad day. Never widen them for convenience.
- **Small local models do not reliably emit JSON.** Not every OpenAI-compatible
  server implements `response_format`, so the loop falls back to extracting the
  first balanced JSON object from prose. A malformed reply is fed back for retry
  and then aborts; it must never be reported as a successful answer.
- **Pods stuck in `Pending`** are almost always resource starvation in Minikube,
  not a bug. Check `minikube start --cpus=4 --memory=6g`.
- Minikube server must be **>= 1.23** for `ttlSecondsAfterFinished` to be stable.

## Environment

- Local cluster: **Minikube** (already installed on the author's machine).
- Python 3.11+, official `kubernetes` client, `openai` client for the endpoint.
  Deps in `requirements.txt`.
- `make` targets in the Makefile are the intended entry points. They use
  `./.venv/bin/python`, so no activation is needed.

## Stage status

Update this table as stages are verified. Do not mark a stage done without the
author confirming the "Verified when" condition actually happened.

| Stage | Status | Verified when |
|---|---|---|
| 0 - cluster up, namespace created | TODO | `kubectl get ns agent-workspace` returns it |
| 1 - spawn a Job that prints and dies | TODO | Job appears and disappears under `kubectl get jobs -w` |
| 2 - retrieve the dead pod's output | TODO | Script prints what the pod wrote |
| 3 - run in-cluster under minimal RBAC | TODO | Orchestrator pod creates Jobs with no admin creds |
| 4 - close the loop with the LLM | TODO | LLM picks a command, sees its output, picks the next |
