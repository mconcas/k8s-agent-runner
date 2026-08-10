"""Stage 2: launch, wait, retrieve. This closes the cycle.

This is the load-bearing piece of the whole project. The pod dies and takes its
state with it; this module is the bridge that carries its output back into the
orchestrator, and later into the LLM's context. Without it you have a batch
launcher, not an agent.

Done when: the script prints what the pod wrote, after the pod is gone.
"""

import os
import sys
import time
import uuid

from kubernetes import client

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "stage1_job"))
from spawn import DEADLINE_SECONDS, build_job, load_cluster_config  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

NAMESPACE = os.getenv("AGENT_NAMESPACE", "agent-workspace")

# Long enough for an image pull on a cold Minikube, short enough to notice a
# hang. Must exceed the Job's own deadline so the Job fails on its own terms
# first and we can report why.
DEFAULT_TIMEOUT = int(os.getenv("AGENT_JOB_TIMEOUT", "180"))

# The command is model-authored, so its output is untrusted in size as well as
# content. These caps are applied by the API server, before anything is read
# into this process.
MAX_LOG_BYTES = int(os.getenv("AGENT_MAX_LOG_BYTES", "16384"))
MAX_LOG_LINES = int(os.getenv("AGENT_MAX_LOG_LINES", "200"))


class JobResult:
    def __init__(self, name: str, succeeded: bool, output: str):
        self.name = name
        self.succeeded = succeeded
        self.output = output

    def __repr__(self) -> str:
        status = "ok" if self.succeeded else "FAILED"
        return f"<JobResult {self.name} {status} {len(self.output)}b>"


def run_job(command: list[str], timeout: int = DEFAULT_TIMEOUT) -> JobResult:
    """Create a Job, block until it terminates, return its output.

    Never raises for an ordinary failure. A command that fails, times out, or
    produces no readable pod is still a result the caller has to reason about,
    and in stage 4 the caller is a language model that needs to be told what
    went wrong rather than have the process die under it.

    Deliberately synchronous. Concurrency belongs to a later iteration; adding
    it now would obscure the mechanics this project exists to teach.
    """
    batch = client.BatchV1Api()
    core = client.CoreV1Api()

    name = f"task-{uuid.uuid4().hex[:8]}"
    batch.create_namespaced_job(namespace=NAMESPACE, body=build_job(name, command))
    print(f"  -> job/{name} created", flush=True)

    try:
        succeeded, reason = _wait_for_completion(batch, name, timeout)
        pod = _find_pod(core, name)
        output = _read_pod_logs(core, pod)

        if not succeeded:
            detail = _describe_failure(reason, pod, timeout)
            output = f"{output}\n{detail}".strip() if output else detail

        return JobResult(name, succeeded, output)
    finally:
        # Always, including on timeout. The TTL only fires for a Job that
        # finished, so a runaway Job left behind here would never be collected.
        _delete_job(batch, name)


def _wait_for_completion(
    batch: client.BatchV1Api, name: str, timeout: int
) -> tuple[bool, str]:
    """Poll until the Job reports success or failure.

    Returns (succeeded, reason), where reason is the Job's failure condition or
    "Timeout" if we gave up first.

    Polling, not watching, on purpose: a watch stream is more efficient but adds
    reconnection handling that hides the state machine you want to see here.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = batch.read_namespaced_job_status(name=name, namespace=NAMESPACE).status
        if status.succeeded:
            return True, ""
        if status.failed:
            return False, _failure_condition(status)
        time.sleep(2)

    return False, "Timeout"


def _failure_condition(status: client.V1JobStatus) -> str:
    """Return the reason string off the Job's terminal condition.

    A Job killed by its deadline is marked FailureTarget/DeadlineExceeded some
    time before the Failed condition lands, so both types are consulted. Reading
    only "Failed" makes a timeout look like an ordinary non-zero exit.
    """
    for condition in status.conditions or []:
        if condition.type in ("Failed", "FailureTarget") and condition.status == "True":
            return condition.reason or "unknown"
    return "unknown"


def _describe_failure(reason: str, pod, timeout: int) -> str:
    """Explain the failure in terms the model can act on."""
    if reason == "DeadlineExceeded":
        return (
            f"(the command was killed after exceeding its "
            f"{DEADLINE_SECONDS}s time limit)"
        )
    if reason == "Timeout":
        return (
            f"(the orchestrator stopped waiting after {timeout}s. A pod stuck in "
            f"Pending usually means the cluster is short on CPU or memory.)"
        )

    # BackoffLimitExceeded is technically accurate and practically useless. The
    # exit code the command actually returned is on the pod.
    code = _exit_code(pod)
    if code is not None:
        return f"(the command exited with code {code})"
    return f"(job failed: {reason})"


def _exit_code(pod) -> int | None:
    if pod is None:
        return None
    for status in pod.status.container_statuses or []:
        terminated = status.state.terminated if status.state else None
        if terminated is not None:
            return terminated.exit_code
    return None


def _find_pod(core: client.CoreV1Api, job_name: str):
    """Return the pod the Job created, or None if it is already gone."""
    pods = core.list_namespaced_pod(
        namespace=NAMESPACE, label_selector=f"job={job_name}"
    ).items
    if not pods:
        return None

    # List order is not creation order, and a failed scheduling attempt can
    # leave more than one pod behind.
    pods.sort(key=lambda p: p.metadata.creation_timestamp)
    return pods[-1]


def _read_pod_logs(core: client.CoreV1Api, pod) -> str:
    """Read the pod's output, capped, and say so when it was capped.

    The pod outlives the Job's completion just long enough for this. That window
    is why we read logs before deleting the Job; reverse the order and the
    output is gone for good.

    _preload_content=False is not optional: the client's primitive deserializer
    coerces the response with str(), so a preloaded read hands back the literal
    text "b'hello\\n'" instead of the log. Read the raw stream and decode it.

    One line and one byte beyond each cap are requested so that truncation is
    detectable. Silently handing a model the tail of an output it believes is
    complete is worse than handing it nothing.
    """
    if pod is None:
        return "(no pod found, it was garbage collected before we could read it)"

    try:
        response = core.read_namespaced_pod_log(
            name=pod.metadata.name,
            namespace=NAMESPACE,
            tail_lines=MAX_LOG_LINES + 1,
            limit_bytes=MAX_LOG_BYTES + 1,
            _preload_content=False,
        )
        raw = response.data
    except client.ApiException as exc:
        return f"(could not read logs: {exc.reason})"

    over_bytes = len(raw) > MAX_LOG_BYTES
    lines = raw.decode("utf-8", errors="replace").strip().split("\n")

    if over_bytes and len(lines) > 1:
        # limit_bytes cuts mid-stream, so the final line is likely a fragment.
        # Output with no newline at all is kept: a fragment beats nothing.
        lines = lines[:-1]

    over_lines = len(lines) > MAX_LOG_LINES
    if over_lines:
        lines = lines[-MAX_LOG_LINES:]

    text = "\n".join(lines)
    if over_bytes or over_lines:
        text += (
            f"\n(truncated: at most the last {MAX_LOG_LINES} lines and "
            f"{MAX_LOG_BYTES} bytes are returned. Narrow the command to see more.)"
        )
    return text


def _delete_job(batch: client.BatchV1Api, name: str) -> None:
    """Remove the Job eagerly.

    The TTL would also do it, but leaving finished Jobs around during a
    multi-step agent run makes the namespace unreadable.
    """
    try:
        batch.delete_namespaced_job(
            name=name, namespace=NAMESPACE, propagation_policy="Background"
        )
    except client.ApiException as exc:
        print(f"  !! could not delete job/{name}: {exc.reason}", flush=True)


def main() -> None:
    load_cluster_config()

    command = ["sh", "-c", "echo 'hello from the ephemeral pod'; ls /etc | head -5"]
    print("running a throwaway job...")
    result = run_job(command)

    print(f"\nsucceeded: {result.succeeded}")
    print("--- output ---")
    print(result.output)
    print("--------------")
    print("\nThe pod is gone. Its output is not.")


if __name__ == "__main__":
    main()
