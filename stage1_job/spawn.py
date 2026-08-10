"""Stage 1: create one ephemeral Job. Nothing else.

No LLM. No log retrieval. The single goal is to see a Job appear, run, and be
cleaned up by its TTL. Run `kubectl get jobs -n agent-workspace -w` in another
terminal while this executes.

Done when: the Job shows COMPLETIONS 1/1, then vanishes once the TTL expires.
"""

import os
import uuid

from kubernetes import client, config

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

NAMESPACE = os.getenv("AGENT_NAMESPACE", "agent-workspace")
IMAGE = os.getenv("RUNNER_IMAGE", "busybox:1.36")

TTL_SECONDS = int(os.getenv("RUNNER_TTL_SECONDS", "60"))
DEADLINE_SECONDS = int(os.getenv("RUNNER_DEADLINE_SECONDS", "120"))
RUN_AS_UID = int(os.getenv("RUNNER_UID", "65534"))
TMP_SIZE_LIMIT = os.getenv("RUNNER_TMP_SIZE", "64Mi")


def build_job(name: str, command: list[str]) -> client.V1Job:
    """Build the Job spec for one throwaway command.

    The command is authored by a language model, so the spec treats it as
    hostile rather than merely untidy:

    ttl_seconds_after_finished      makes the Job ephemeral
    active_deadline_seconds         bounds a command that never exits
    backoff_limit=0                 a failed command fails once, no retries
    restart_policy=Never            the pod does not resurrect itself
    resources                       bounds CPU and memory
    automount_service_account_token no API credentials inside the pod
    security_context                non-root, no privilege escalation, no
                                    capabilities, read-only root filesystem

    The read-only root filesystem means a command that needs scratch space must
    use /tmp, which is a size-capped emptyDir that dies with the pod.
    """
    container = client.V1Container(
        name="runner",
        image=IMAGE,
        command=command,
        resources=client.V1ResourceRequirements(
            requests={"cpu": "50m", "memory": "64Mi"},
            limits={"cpu": "500m", "memory": "256Mi"},
        ),
        volume_mounts=[client.V1VolumeMount(name="tmp", mount_path="/tmp")],
        security_context=client.V1SecurityContext(
            allow_privilege_escalation=False,
            read_only_root_filesystem=True,
            run_as_non_root=True,
            run_as_user=RUN_AS_UID,
            capabilities=client.V1Capabilities(drop=["ALL"]),
            seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
        ),
    )

    pod_spec = client.V1PodSpec(
        restart_policy="Never",
        automount_service_account_token=False,
        containers=[container],
        volumes=[
            client.V1Volume(
                name="tmp",
                empty_dir=client.V1EmptyDirVolumeSource(size_limit=TMP_SIZE_LIMIT),
            )
        ],
    )

    return client.V1Job(
        metadata=client.V1ObjectMeta(name=name, labels={"app": "agent-runner"}),
        spec=client.V1JobSpec(
            ttl_seconds_after_finished=TTL_SECONDS,
            active_deadline_seconds=DEADLINE_SECONDS,
            backoff_limit=0,
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(
                    labels={"app": "agent-runner", "job": name}
                ),
                spec=pod_spec,
            ),
        ),
    )


def load_cluster_config() -> None:
    """Pick up in-cluster credentials when present, the kubeconfig otherwise.

    Stages 1 and 2 run from the laptop; stage 3 runs the same code inside a pod.
    This is the only difference between the two, so it is resolved here rather
    than by editing source per stage.
    """
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def main() -> None:
    load_cluster_config()
    batch = client.BatchV1Api()

    name = f"hello-{uuid.uuid4().hex[:8]}"
    job = build_job(name, ["sh", "-c", "echo ciao from $(hostname)"])

    batch.create_namespaced_job(namespace=NAMESPACE, body=job)
    print(f"created job/{name} in namespace {NAMESPACE}")
    print(f"watch it:  kubectl get jobs -n {NAMESPACE} -w")
    print(f"its logs:  kubectl logs -n {NAMESPACE} -l job={name}")


if __name__ == "__main__":
    main()
