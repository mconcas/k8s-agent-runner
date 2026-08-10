# k8s-agent-runner

An LLM decides what to run. Kubernetes runs it in an ephemeral pod. The output
goes back to the LLM, which decides the next step.

Built by hand, in stages, to learn the primitives that `kagent` and `Hortator`
abstract away. The model is never hosted here: the orchestrator talks to any
OpenAI-compatible endpoint, and the default target is a local server.

## Setup

```bash
minikube start --cpus=4 --memory=6g
kubectl version                     # server must be >= 1.23
make venv
cp .env.example .env                # then edit OPENAI_BASE_URL
```

`make venv` creates `.venv` and installs the dependencies. Every `make` target
uses that interpreter, so no activation is needed.

## Configuration

Read from the environment, or from a gitignored `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `OPENAI_BASE_URL` | `http://localhost:11434/v1` | Any OpenAI-compatible endpoint |
| `OPENAI_API_KEY` | `not-needed` | Ignored by most local servers |
| `AGENT_MODEL` | first model the endpoint advertises | Model id |
| `AGENT_NAMESPACE` | `agent-workspace` | Namespace for every Job |
| `RUNNER_IMAGE` | `busybox:1.36` | Image the commands run in |
| `AGENT_MAX_STEPS` | `8` | Ceiling on agent iterations |
| `AGENT_MAX_LOG_BYTES` | `16384` | Cap on output returned per step |
| `AGENT_MAX_LOG_LINES` | `200` | Cap on lines returned per step |
| `RUNNER_DEADLINE_SECONDS` | `120` | Wall-clock limit per command |

## Stages

Each stage must work on its own before the next one starts.

**Stage 1, spawn.** No LLM. Create one Job that prints a line and exits.

```bash
make stage1
kubectl get jobs -n agent-workspace -w
```

**Stage 2, collect.** Wait for the Job, find its pod, read the logs. This is the
full cycle: launch, execute, retrieve.

```bash
make stage2
```

**Stage 3, least privilege.** Apply a dedicated ServiceAccount and a
namespace-scoped Role, then assert both what is granted and what is denied.

```bash
make stage3
```

Moving the orchestrator itself into the cluster is not done. It needs an image
containing this code; the RBAC it would run under is in place and verified.

**Stage 4, the loop.** Attach the LLM. It proposes a command, the orchestrator
runs it in a Job and returns the output, it decides what comes next.

```bash
make stage4 TASK="check whether the api service responds on /healthz"
```

## What actually matters

Spawning pods is easy. The hard part is that ephemeral pods die and take their
state with them. The bridge that carries output back into the LLM's context is
what makes this an agent instead of a batch launcher. That bridge is stage 2.

## Scope

The agent works against applications through their own interfaces, HTTP and CLI,
not through the Kubernetes API. It does not manage the cluster. Kubernetes is the
execution substrate.

## Security posture

An LLM writing commands that become pods is arbitrary code execution driven by a
probabilistic model. What contains it:

- Namespace-scoped `Role` only, no `ClusterRole`. `make stage3` asserts that
  secrets, `pods/exec`, other namespaces, and cluster-scoped resources are all
  denied.
- Runner pods get no ServiceAccount token, run as uid 65534, drop all
  capabilities, cannot escalate privileges, and have a read-only root
  filesystem. Only `/tmp` is writable, as a size-capped emptyDir.
- The namespace enforces the `restricted` Pod Security Standard, so a runner pod
  that lost its securityContext is rejected at admission rather than started.
- Every Job sets `ttlSecondsAfterFinished`, `activeDeadlineSeconds`,
  `backoffLimit: 0`, and CPU and memory limits.
- Output is capped in bytes and lines by the API server, and truncation is
  reported to the model rather than hidden.

What does not contain it: **network egress**. Runner pods can reach the internet
and the API server, though without credentials the latter is of limited use.
`manifests/networkpolicy.yaml` restricts egress to DNS and the local namespace,
but Minikube's default bridge CNI accepts NetworkPolicy objects and ignores them.

```bash
make netpol         # apply the policy
make netpol-check   # run a real pod and see whether egress is actually blocked
```

`netpol-check` exits non-zero when the policy is not enforced. To make it real,
start Minikube with `--cni=calico`.

## Troubleshooting

- Pods stuck in `Pending` are almost always resource starvation in Minikube, not
  a bug. Check `minikube start --cpus=4 --memory=6g`.
- A dormant Minikube that misbehaves can be recreated with
  `minikube delete && minikube start`.
