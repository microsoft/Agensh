"""Build the runtime images a plan needs and freeze their identities before inference."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from .util import ROOT, canonical_hash, sha256

# The team services' images: name -> (Dockerfile, build context), from the checkout's root. The
# identity service is built from core/ so that it can take the shared run clock (core/common).
SHARED = {
    "agent_base": ("core/agent/Dockerfile.base", "core/agent"),
    "router": ("core/mini-router/Dockerfile", "core/mini-router"),
    "board": ("core/board-service/Dockerfile", "core/board-service"),
    "bootstrap": ("core/docker/bootstrap/Dockerfile", "core/docker/bootstrap"),
    "secret_service": ("core/secret-service/Dockerfile", "core"),
}
# What those builds read.
SHARED_CONTEXTS = ("core/mini-router", "core/board-service", "core/secret-service", "core/common",
                   "core/docker/bootstrap")
INFRA = dict(gitea="docker.gitea.com/gitea:1.22.6", nginx="nginx:1.27-alpine", mysql="mysql:8.4",
             mattermost="mattermost/mattermost-team-edition:10.6", proxy="python:3.13-slim")
# A harness other than Copilot: its name and the worker Dockerfile's release argument.
NATIVE = dict(claude=("Claude Code", "CLAUDE_CLI_VERSION"), codex=("Codex", "CODEX_CLI_VERSION"))


class Commands:
    def __init__(self, docker):
        self.docker = list(docker)

    def run(self, command, **kwargs):
        return subprocess.run([str(x) for x in command], check=True, **kwargs)

    def capture(self, command, **kwargs):
        return self.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs).stdout.strip()

    def docker_run(self, *args, **kwargs):
        return self.run(self.docker + list(args), **kwargs)

    def docker_capture(self, *args, **kwargs):
        return self.capture(self.docker + list(args), **kwargs)

    def inspect(self, image):
        return json.loads(self.docker_capture("image", "inspect", image))[0]

    def require_image(self, image):
        try:
            return self.inspect(image)
        except subprocess.CalledProcessError:
            self.docker_run("pull", image, stdout=subprocess.DEVNULL)
            return self.inspect(image)


def build(commands: Commands, image: str, dockerfile: Path, context: Path, log: Path, fingerprint: str,
          arguments: dict | None = None):
    try:
        metadata = commands.inspect(image)
        if (metadata.get("Config", {}).get("Labels") or {}).get("org.agensh.build") == fingerprint:
            return metadata
        raise ValueError("Refusing to overwrite an existing image with different provenance: " + image)
    except subprocess.CalledProcessError:
        pass
    command = ["build", "--file", str(dockerfile), "--tag", image, "--label", "org.agensh.build=" + fingerprint]
    for key, value in (arguments or {}).items():
        command.extend(["--build-arg", key + "=" + value])
    command.append(str(context))
    with log.open("w") as stream:
        commands.docker_run(*command, stdout=stream, stderr=subprocess.STDOUT)
    return commands.inspect(image)


def image_record(metadata: dict) -> dict:
    return dict(id=metadata["Id"], repo_digests=metadata.get("RepoDigests", []))


def build_reference(commands: Commands, image_id: str) -> str:
    # BuildKit treats FROM sha256:<id> as a registry name. Use a private, content-
    # addressed local tag for FROM while recording the actual image ID everywhere.
    reference = "agensh-deepswe-input:" + image_id.removeprefix("sha256:")
    try:
        metadata = commands.inspect(reference)
    except subprocess.CalledProcessError:
        commands.docker_run("tag", image_id, reference)
        metadata = commands.inspect(reference)
    if metadata["Id"] != image_id:
        raise ValueError("An immutable build-input tag points to a different image")
    return reference


def version_matches(output: str, expected: str) -> bool:
    # The CLI prints "GitHub Copilot CLI 1.0.122. Run 'copilot update' ...": a sentence-ending
    # period is valid, while another numeric version component is not.
    return bool(re.search(r"(?<![\d.])" + re.escape(expected) + r"(?![\d-]|\.\d)", output))


def cli_flags(help_text: str) -> dict:
    if "--reasoning-effort" in help_text:
        effort = "--reasoning-effort"
    elif "--effort" in help_text:
        effort = "--effort"
    else:
        raise ValueError("Installed Copilot CLI advertises no supported reasoning-effort option")
    return dict(effort=effort, no_remote="--no-remote" in help_text)


def shared_context_hashes() -> dict:
    """Every shared image's build inputs; these services are part of the method."""
    hashes = {}
    for directory in SHARED_CONTEXTS:
        for item in sorted((ROOT / directory).rglob("*")):
            # By the parts of its path in the checkout: a checkout kept under a directory named dist is hashed.
            if (item.is_file() and not {"node_modules", "__pycache__", "dist"} & set(item.relative_to(ROOT).parts)
                    and item.suffix not in (".pyc", ".log")):
                hashes[str(item.relative_to(ROOT))] = sha256(item.read_bytes())
    return hashes


def prepare_shared(commands: Commands, config: dict, fingerprint: str, logs: Path) -> dict:
    """Build the team services' images and pin the third-party ones."""
    result = dict(shared={}, infra={})
    for name, (dockerfile, context) in SHARED.items():
        image = config["images"].get(name, f"agensh-deepswe-{name.replace('_', '-')}:{fingerprint[:16]}")
        metadata = build(commands, image, ROOT / dockerfile, ROOT / context, logs / (name + ".log"), fingerprint)
        result["shared"][name] = image_record(metadata)
    for name, image in INFRA.items():
        result["infra"][name] = image_record(commands.require_image(image))
    return result


def build_worker(commands: Commands, config: dict, task_id: str, tag: str, input_id: str,
                 agent_base_id: str, worker_dockerfile: Path, logs: Path) -> tuple[dict, dict]:
    """The task's worker image: the harness image (core/agent/Dockerfile on the task's image), then
    DeepSWE's layer on it. Returns the image's metadata and what its harness reports about itself."""
    harness_name = config["harness"]
    native = NATIVE.get(harness_name)
    arguments = dict(TASK_IMAGE=build_reference(commands, input_id),
                     AGENT_BASE_IMAGE=build_reference(commands, agent_base_id),
                     AGENT_HARNESS=harness_name)
    arguments[native[1] if native else "COPILOT_CLI_VERSION"] = (
        config["harness_version"] if native else config["copilot_version"])
    harness = build(commands, f"agensh-deepswe-harness:{task_id}-{tag}", ROOT / "core/agent/Dockerfile", ROOT,
                    logs / (task_id + "-harness.log"), tag, arguments)
    worker = build(commands, f"agensh-deepswe-worker:{task_id}-{tag}", worker_dockerfile, ROOT,
                   logs / (task_id + "-worker.log"), tag,
                   dict(HARNESS_IMAGE=build_reference(commands, harness["Id"])))

    def cli(*arguments):
        return commands.docker_capture("run", "--rm", "--network", "none", "--entrypoint",
                                       f"/usr/local/bin/{harness_name}-wrapped", worker["Id"], *arguments)
    if native:
        version = cli("--version")
        if not version_matches(version, config["harness_version"]):
            raise RuntimeError(f"Built worker does not contain the configured {native[0]} release")
        return worker, dict(harness_version_output=version)
    version = cli("--no-auto-update", "--version")
    if not version_matches(version, config["copilot_version"]):
        raise RuntimeError("Built worker does not contain the configured Copilot release")
    return worker, dict(copilot_version_output=version, copilot_flags=cli_flags(cli("--no-auto-update", "--help")))


def read_prepared(run_dir: Path, plan: dict) -> dict:
    value = json.loads((run_dir / "prepared.json").read_text())
    if value["plan_sha256"] != plan["plan_sha256"]:
        raise ValueError("Prepared images belong to a different plan")
    if canonical_hash({k: v for k, v in value.items() if k != "prepared_sha256"}) != value["prepared_sha256"]:
        raise ValueError("Prepared image manifest checksum mismatch")
    return value
