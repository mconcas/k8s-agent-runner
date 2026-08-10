"""Stage 4: close the loop.

The LLM proposes a shell command. We run it in an ephemeral pod. We hand the
output back. It decides the next step. That cycle, observe, reason, act,
re-observe, is what separates an agent from a script that calls a model once.

The endpoint is any OpenAI-compatible server. The default target is a local one
(llama.cpp, vLLM, Ollama, LM Studio); a hosted endpoint works the same way with
a real key. The model is never hosted here.

Do not run this until stages 1-3 are verified. It depends on all of them.

Usage:
    export OPENAI_BASE_URL=http://localhost:11434/v1
    python stage4_agent/loop.py "check whether /etc/hosts mentions localhost"
"""

import json
import os
import sys

from kubernetes import client

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "stage1_job"))
sys.path.insert(0, os.path.join(_ROOT, "stage2_logs"))
from run_and_collect import run_job  # noqa: E402
from spawn import load_cluster_config  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

BASE_URL = os.getenv("OPENAI_BASE_URL", "http://localhost:11434/v1")

# Local servers ignore the key but the client library still requires one.
API_KEY = os.getenv("OPENAI_API_KEY") or "not-needed"

# A hard ceiling, not a suggestion. Every step is a cold pod plus an LLM call,
# and a model that misreads its own output will happily loop forever.
MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "8"))

# Consecutive malformed replies tolerated before giving up. Small local models
# fence their JSON or wrap it in prose; that is recoverable. A model that cannot
# produce one object in three tries is the wrong model for this.
MAX_PARSE_FAILURES = 3

# Local endpoints are often served with a short context. Keep the task plus a
# sliding window of recent exchanges rather than resending everything.
HISTORY_WINDOW = int(os.getenv("AGENT_HISTORY_WINDOW", "6"))

SYSTEM_PROMPT = """You drive work on a Kubernetes cluster by running shell \
commands inside ephemeral busybox pods. Each command runs in a FRESH pod with no \
memory of previous ones: no state, no files, no working directory carries over. \
Anything you need must be re-established in every command.

The pod runs as an unprivileged user with a read-only filesystem, holds no \
cluster credentials, and has no kubectl. Only /tmp is writable. You interact with \
applications through their own interfaces: HTTP via wget, and plain shell \
utilities.

Respond with JSON only, no prose and no markdown fences:
  {"action": "run", "command": "<shell command>", "why": "<one line>"}
  {"action": "done", "answer": "<what you concluded>"}

Prefer one focused command per step. If a command fails, read the error before \
trying something else."""


def resolve_model(llm) -> str:
    """Return the configured model, or the first the endpoint advertises.

    Local servers each expose their own model names, so hardcoding a default
    would be wrong everywhere except one machine.
    """
    configured = os.getenv("AGENT_MODEL", "").strip()
    if configured:
        return configured

    try:
        available = llm.models.list().data
    except Exception as exc:
        sys.exit(f"cannot reach {BASE_URL}: {exc}")

    if not available:
        sys.exit(f"{BASE_URL} advertises no models; set AGENT_MODEL explicitly")

    chosen = available[0].id
    print(f"AGENT_MODEL unset, using {chosen} from {BASE_URL}")
    return chosen


def extract_json(text: str) -> dict:
    """Pull the first complete JSON object out of a model response.

    Scans for a balanced brace pair while respecting string literals, which
    handles fenced output, leading prose, and trailing commentary alike.
    Raises ValueError when there is nothing parseable.
    """
    depth = 0
    start = None
    in_string = False
    escaped = False

    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start is not None:
                return json.loads(text[start : index + 1])

    raise ValueError("no JSON object in response")


class Conversation:
    """The messages sent to the model, and the JSON mode we settled on.

    The model is stateless. This conversation exists only because we hand the
    whole thing back on every call, which is also why it has to be trimmed.
    """

    def __init__(self, llm, model: str, task: str):
        self.llm = llm
        self.model = model
        self.messages = [{"role": "user", "content": f"Task: {task}"}]
        self.json_mode = True

    def _window(self) -> list[dict]:
        if len(self.messages) <= HISTORY_WINDOW + 1:
            return self.messages
        return self.messages[:1] + self.messages[-HISTORY_WINDOW:]

    def ask(self) -> str:
        """One turn of reasoning. Returns the raw assistant text."""
        request = {
            "model": self.model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + self._window(),
            "temperature": 0,
            "max_tokens": 1000,
        }
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}

        try:
            response = self.llm.chat.completions.create(**request)
        except Exception as exc:
            # Not every OpenAI-compatible server implements JSON mode. Drop it
            # once and fall back to parsing prose.
            if self.json_mode and _is_bad_request(exc):
                print("  (endpoint rejected JSON mode, falling back)")
                self.json_mode = False
                return self.ask()
            raise

        return (response.choices[0].message.content or "").strip()

    def record(self, assistant_text: str, user_text: str) -> None:
        self.messages.append({"role": "assistant", "content": assistant_text})
        self.messages.append({"role": "user", "content": user_text})


def _is_bad_request(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 400 or "response_format" in str(exc)


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit('usage: python stage4_agent/loop.py "<task>"')
    task = sys.argv[1]

    try:
        from openai import OpenAI
    except ImportError:
        sys.exit("pip install -r requirements.txt")

    load_cluster_config()
    llm = OpenAI(base_url=BASE_URL, api_key=API_KEY)
    chat = Conversation(llm, resolve_model(llm), task)

    parse_failures = 0

    for step in range(1, MAX_STEPS + 1):
        print(f"\n=== step {step}/{MAX_STEPS} ===")

        try:
            raw = chat.ask()
        except Exception as exc:
            sys.exit(f"LLM call failed: {exc}")

        try:
            decision = extract_json(raw)
        except ValueError:
            parse_failures += 1
            if parse_failures >= MAX_PARSE_FAILURES:
                sys.exit(f"model did not return usable JSON: {raw[:300]}")
            print(f"  unparseable reply, retrying ({parse_failures})")
            chat.record(
                raw,
                "That was not valid JSON. Reply with a single JSON object and "
                "nothing else.",
            )
            continue

        parse_failures = 0

        if decision.get("action") == "done":
            print(f"\nANSWER: {decision.get('answer')}")
            return

        command = decision.get("command")
        if not command:
            chat.record(
                raw,
                'No command given. Reply with {"action": "run", "command": ...} '
                'or {"action": "done", "answer": ...}.',
            )
            continue

        print(f"  reason:  {decision.get('why', '-')}")
        print(f"  command: {command}")

        try:
            result = run_job(["sh", "-c", command])
            succeeded, output = result.succeeded, result.output
        except client.ApiException as exc:
            succeeded, output = False, f"(cluster rejected the job: {exc.reason})"

        print(f"  output:  {output[:400]}")

        # The feedback injection. This single append is the agent loop;
        # everything else is scaffolding around it. run_job has already capped
        # the output, so nothing is silently dropped here.
        chat.record(
            json.dumps(decision),
            f"exit: {'success' if succeeded else 'failure'}\noutput:\n{output}",
        )

    sys.exit(f"hit the {MAX_STEPS}-step ceiling without concluding")


if __name__ == "__main__":
    main()
