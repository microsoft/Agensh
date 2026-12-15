"""Replay Agensh's frozen submission through Harbor's official DeepSWE verifier.

This agent makes no model calls. The actual native sessions belong to the source
Agensh attempt; replay only transfers its committed tree to Harbor for grading.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex

from harbor.agents.base import BaseAgent

from .usage import sum_known
from .util import sha256


QUOTED = re.compile(rb'\\([0-7]{3}|.)', re.S)
ESCAPES = {b'a': b'\a', b'b': b'\b', b'f': b'\f', b'n': b'\n', b'r': b'\r', b't': b'\t', b'v': b'\v'}


def unquote(name: bytes) -> bytes:
    """A path as Git writes it in a patch: in double quotes with C escapes when it has unusual bytes."""
    if not name.startswith(b'"'):
        return name
    return QUOTED.sub(lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3 else ESCAPES.get(m[1], m[1]), name[1:-1])


def created_paths(patch: bytes) -> list[bytes]:
    """The paths a Git patch creates (new files, and the targets of renames and copies), relative to the
    repository."""
    paths, current = [], None
    for line in patch.split(b'\n'):
        if line.startswith(b'diff --git '):
            rest = line[len(b'diff --git '):]
            if rest.startswith(b'"'):
                second = rest.index(b' "', 1) + 1 if b'" "' in rest else rest.index(b' b/') + 1
                current = unquote(rest[second:])[2:]
            else:
                half = (len(rest) - 1) // 2
                current = rest[half + 1:][2:] if rest[:half][2:] == rest[half + 1:][2:] else None
        elif line.startswith(b'new file mode ') and current is not None:
            paths.append(current)
        elif line.startswith((b'rename to ', b'copy to ')):
            paths.append(unquote(line.split(b' to ', 1)[1]))
    return paths


class PatchReplayAgent(BaseAgent):
    def __init__(self, *args, submission_dir: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = Path(submission_dir).resolve()
        self.submission = json.loads((self.source / "submission.json").read_text())
        self.patch = self.source / "model.patch"
        if sha256(self.patch.read_bytes()) != self.submission["patch_sha256"]:
            raise ValueError("Agensh submission checksum mismatch")

    @staticmethod
    def name():
        return "agensh-patch-replay"

    def version(self):
        return "0.1.0"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        base = self.submission["base_commit"]
        tree = self.submission["tree_id"]
        if not re.fullmatch(r"[0-9a-f]{40,64}", base):
            raise ValueError("Invalid base commit")
        await environment.upload_file(self.patch, "/tmp/agensh-model.patch")
        # All paths and metadata are host-controlled; source files arrive only via git apply.
        command = (
            "set -eu; cd /app; "
            "git config --global --add safe.directory /app; "
            f"test \"$(git rev-parse HEAD)\" = {shlex.quote(base)}; "
            "test -z \"$(git status --porcelain --untracked-files=no)\"; "
        )
        if self.submission["patch_bytes"]:
            # A path the submission creates may hold an untracked file the verifier's image left there (the
            # tracked ones are the base's, checked above): the submission's version takes its place.
            created = created_paths(self.patch.read_bytes())
            if created:
                listing = self.logs_dir / "agensh-created-paths"
                listing.write_bytes(b"\0".join(created) + b"\0")
                await environment.upload_file(listing, "/tmp/agensh-created-paths")
                command += "xargs -0 -r rm -rf -- < /tmp/agensh-created-paths; "
            command += "git -c core.hooksPath=/dev/null apply --index --binary /tmp/agensh-model.patch; "
        command += (
            f"test \"$(git write-tree)\" = {shlex.quote(tree)}; "
            "if ! git diff --cached --quiet; then "
            "git -c core.hooksPath=/dev/null -c user.name=Agensh "
            "-c user.email=agensh@deepswe.local commit -qm 'Agensh frozen submission'; fi"
        )
        result = await environment.exec(command, user="root")
        if result.return_code != 0:
            raise RuntimeError("Agensh patch replay failed: " + (result.stderr or result.stdout or ""))
        status = json.loads((self.source / "status.json").read_text())
        usages = status.get("usage", [])
        context.n_input_tokens = sum_known([u.get("input_tokens") for u in usages])
        context.n_cache_tokens = sum_known([u.get("cache_read_tokens") for u in usages])
        context.n_output_tokens = sum_known([u.get("output_tokens") for u in usages])
        context.cost_usd = sum_known([u.get("cost_usd") for u in usages])
        context.metadata = dict(source_attempt=str(self.source), workers=status["workers"],
                                submitted_commit=self.submission["head_commit"],
                                patch_sha256=self.submission["patch_sha256"], inference="external Agensh native sessions")
        (self.logs_dir / "agensh-submission.json").write_text(json.dumps(context.metadata, indent=2) + "\n")
