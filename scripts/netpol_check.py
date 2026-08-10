"""Report whether the runner egress policy is actually enforced.

A NetworkPolicy on a cluster without a policy-capable CNI is accepted by the API
server and then ignored, which looks identical to a working control until
someone checks. This runs a real runner pod and tries to leave the cluster.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "stage1_job"))
sys.path.insert(0, os.path.join(_ROOT, "stage2_logs"))
from run_and_collect import run_job  # noqa: E402
from spawn import load_cluster_config  # noqa: E402

PROBE = "wget -q -T 6 -O /dev/null http://example.com && echo REACHED || echo BLOCKED"


def main() -> None:
    load_cluster_config()
    print("probing egress from a runner pod...")
    output = run_job(["sh", "-c", PROBE]).output
    print(f"  {output}")

    if "BLOCKED" in output:
        print("\negress is restricted: the policy is enforced.")
        return

    print(
        "\negress is NOT restricted. The NetworkPolicy is either unapplied or "
        "ignored by the CNI.\nMinikube's default bridge CNI ignores it; restart "
        "with `minikube start --cni=calico`."
    )
    sys.exit(1)


if __name__ == "__main__":
    main()
