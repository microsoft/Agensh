"""Build runtime images and freeze Docker image identities before inference."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

from .images import (Commands, build_worker, cli_flags, image_record, prepare_shared, read_prepared,
                                  shared_context_hashes, version_matches)
from .settings import check_skill_environment, harness_release
from .util import canonical_hash, write_json

from .tasks import TASK, load_plan

__all__ = ["Commands", "cli_flags", "load_prepared", "prepare", "version_matches"]

PROBE = """import json,subprocess,sys
def git(*args):
    return subprocess.check_output(['git','-c','safe.directory=/app','-C','/app',*args],text=True).strip()
base=git('rev-parse',sys.argv[1]+'^{commit}')
head=git('rev-parse','HEAD')
if base != head: raise SystemExit('task image HEAD is not the selected base commit')
if git('status','--porcelain','--untracked-files=no'): raise SystemExit('task image has tracked modifications')
print(json.dumps({'base_commit':base}))
"""


def prepare(run_dir: Path, commands: Commands | None = None, jobs: int = 1) -> dict:
    plan = load_plan(run_dir)
    check_skill_environment(plan["config"])
    path = run_dir / "prepared.json"
    if path.exists():
        raise ValueError("Preparation already exists; use its pinned images or create a new plan")
    commands = commands or Commands(plan["config"]["docker"])
    logs = run_dir / "build-logs"
    logs.mkdir(exist_ok=True)
    config = plan["config"]
    fingerprint = canonical_hash(dict(source=plan["source_hashes"], services=shared_context_hashes(),
                                     harness=config["harness"], harness_version=harness_release(config)))
    result = dict(plan_sha256=plan["plan_sha256"], build_sha256=fingerprint,
                  **prepare_shared(commands, config, fingerprint, logs), tasks={})
    lock = threading.Lock()

    def prepare_task(task):
        task_id = task["name"].split("/")[-1]
        original = commands.require_image(task["image"])
        input_id = original["Id"]
        probe = json.loads(commands.docker_capture("run", "--rm", "--network", "none", "--entrypoint",
                                                  "python3", input_id, "-c", PROBE, task["base_commit"]))
        tag = canonical_hash(dict(build=fingerprint, task=task["hashes"], base_image=input_id))[:20]
        worker, harness = build_worker(commands, config, task_id, tag, input_id,
                                       result["shared"]["agent_base"]["id"], TASK / "docker/Dockerfile", logs)
        record = dict(base=image_record(original), worker=image_record(worker),
                      base_commit=probe["base_commit"], **harness)
        with lock:
            result["tasks"][task["name"]] = record
            # Persist partial preparation for diagnosis without publishing prepared.json.
            write_json(run_dir / "preparing.json", result)

    # Tasks build independently, `jobs` at a time; the first failure stops the preparation: the builds not
    # started yet are not, and those running finish before it is raised.
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(prepare_task, task) for task in plan["tasks"]]
        for future in futures:
            try:
                future.result()
            except BaseException:
                for pending in futures:
                    pending.cancel()
                raise
    result["tasks"] = {task["name"]: result["tasks"][task["name"]] for task in plan["tasks"]}
    result["prepared_sha256"] = canonical_hash(result)
    write_json(path, result)
    (run_dir / "preparing.json").unlink(missing_ok=True)
    return result


def load_prepared(run_dir: Path, plan: dict) -> dict:
    return read_prepared(run_dir, plan)
