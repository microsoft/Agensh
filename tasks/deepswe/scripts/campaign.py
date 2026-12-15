"""Stagger independent sequential task chains and overlap grading with inference."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
import datetime
import json
from pathlib import Path
import threading
import time

from . import networks
from .attempt import egress_network, host_lock, stop_on_signals
from .state import attempt_state
from .util import check_credentials, now, write_json

from .evaluate import evaluate_all
from .prepare import Commands, load_prepared
from .report import summarize
from .runner import DEFAULT_SUBNET_POOL, Attempt
from .settings import check_skill_environment, same_skill_settings
from .tasks import load_plan, trials

# What a recovery may not change: the model, its harness and their limits.
MODEL_SETTINGS = ("model", "provider", "wire_model", "harness", "harness_version", "copilot_version",
                  "reasoning_effort", "max_prompt_tokens", "max_output_tokens")


def build_chains(plan: dict, stagger_seconds: int = 300, chain_length: int = 5, rotate_repeats: bool = False) -> list[dict]:
    tasks = [task["name"] for task in plan["tasks"]]
    if type(chain_length) is not int or chain_length < 1:
        raise ValueError("chain_length must be a positive integer")
    if not tasks or len(set(tasks)) != len(tasks):
        raise ValueError("This campaign requires distinct tasks")
    if type(stagger_seconds) is not int or stagger_seconds < 0:
        raise ValueError("stagger_seconds must be a nonnegative integer")
    # Each chain runs one group, chain_length consecutive tasks of the suite; the last group has the tasks left
    # over when chain_length does not divide the suite.
    groups = [tasks[i:i + chain_length] for i in range(0, len(tasks), chain_length)]
    config = plan["config"]
    counts = {n: trials(config, n) for n in config["workers"]}
    indexed = {(a["task"], a["workers"], a["repeat"]): a for a in plan["attempts"]}
    if len(indexed) != len(plan["attempts"]):
        raise ValueError("Duplicate campaign attempt")
    chains = []
    # Start every group for each team size; the later repeats of sizes with more trials follow.
    for repeat in range(1, max(counts.values()) + 1):
        for workers in config["workers"]:
            if repeat > counts[workers]:
                continue
            for group_index, names in enumerate(groups, 1):
                if rotate_repeats:
                    # Each repeat starts its group one task later than the one before, so that the repeats of a
                    # task do not run it at the same time (in a group of at least as many tasks as repeats).
                    shift = (repeat - 1) % len(names)
                    names = names[shift:] + names[:shift]
                attempts = [indexed[(name, workers, repeat)] for name in names]
                chains.append(dict(id=f"g{group_index}-n{workers}-r{repeat:02d}",
                                   index=len(chains), group=group_index, workers=workers, repeat=repeat,
                                   offset_seconds=len(chains) * stagger_seconds,
                                   tasks=names, attempts=[a["directory"] for a in attempts]))
    assigned = [directory for chain in chains for directory in chain["attempts"]]
    if sorted(assigned) != sorted(a["directory"] for a in plan["attempts"]):
        raise ValueError("Every planned attempt must belong to exactly one chain")
    return chains


def allocate_subnets(chains, occupied, pool=DEFAULT_SUBNET_POOL):
    """Each chain with the subnets of its attempts, reserved for the whole campaign."""
    subnets = networks.allocate_subnets([directory for chain in chains for directory in chain["attempts"]],
                                        occupied, pool)
    return [chain | dict(network_subnets={directory: subnets[directory] for directory in chain["attempts"]})
            for chain in chains]


def reserved_subnets(campaign_dir: Path) -> list[str]:
    """The subnets a campaign reserved for its chains, whether or not their networks exist yet."""
    manifest = json.loads((campaign_dir / "campaign.json").read_text())
    return [subnet for chain in manifest["chains"] for reserved in (chain.get("network_subnets") or {}).values()
            for subnet in reserved.values()]


def validate_recovery(plan: dict, parent_dir: Path, chain_length: int = 5) -> dict:
    """A recovery replaces attempts of another campaign that failed before their inference started,
    while that campaign's other chains may still be running."""
    parent = load_plan(parent_dir, verify=False)
    if parent_dir.resolve() == Path(plan['config']['run_dir']).resolve():
        raise ValueError("Recovery needs a fresh run directory")
    if plan['tasks'] != parent['tasks'] or plan['dataset'] != parent['dataset']:
        raise ValueError("Recovery must use the original tasks and dataset")
    for key in MODEL_SETTINGS:
        if plan['config'].get(key) != parent['config'].get(key):
            raise ValueError("Recovery changed the original model settings: " + key)
    # Nor the skills: a plan's come from its configuration and from the shell it was planned in.
    if not same_skill_settings(plan, parent):
        raise ValueError("Recovery changed the original skill settings")
    sizes = set(plan['config']['workers'])
    originals = {(a['task'], a['workers'], a['repeat']): a for a in parent['attempts'] if a['workers'] in sizes}
    replacements = {(a['task'], a['workers'], a['repeat']): a for a in plan['attempts']}
    if not originals or originals.keys() != replacements.keys():
        raise ValueError("Recovery must replace exactly the original attempts of its team sizes")
    for key, original in originals.items():
        replacement = replacements[key]
        if any(original[field] != replacement[field] for field in ('budget', 'prompt_hashes')):
            raise ValueError("Recovery changed an original budget or prompt")
        directory = parent_dir / original['directory']
        status = json.loads((directory / 'status.json').read_text())
        if (status['status'] != 'failed' or status.get('inference_started_at')
                or status.get('submission') or status.get('usage')
                or (directory / 'submission.json').exists() or (directory / 'evaluation.json').exists()):
            raise ValueError("Recovery refused an attempt that may have started inference: " + original['directory'])
    manifest = json.loads((parent_dir / 'campaign.json').read_text())
    remaining_workers = 0
    for chain in manifest['chains']:
        status = json.loads((parent_dir / 'chains' / chain['id'] / 'status.json').read_text())['status']
        if chain['workers'] in sizes and status != 'complete_with_errors':
            raise ValueError("An original chain being recovered has not stopped")
        if status not in ('complete', 'complete_with_errors', 'cancelled'):
            remaining_workers += chain['workers']
    recovery_workers = sum(c['workers'] for c in build_chains(plan, chain_length=chain_length))
    if remaining_workers + recovery_workers > parent['config']['max_active_workers']:
        raise ValueError("Recovery would exceed the original peak worker limit")
    if (parent_dir / 'recovery.json').exists():
        raise ValueError("A recovery is already recorded for this campaign")
    return dict(run_dir=str(parent_dir.resolve()), plan_sha256=parent['plan_sha256'],
                original_attempts=[a['directory'] for a in originals.values()],
                peak_agent_workers=remaining_workers + recovery_workers)


def execute_chain(plan, prepared, chain, evaluation_pool, stop, network, start_mono):
    run_dir = Path(plan["config"]["run_dir"])
    state_path = run_dir / "chains" / chain["id"] / "status.json"
    state = dict(chain=chain["id"], workers=chain["workers"], repeat=chain["repeat"],
                 group=chain["group"], status="scheduled", tasks_finished=0,
                 evaluations_queued=0, inference_errors=[], evaluation_errors=[])

    def update(**values):
        state.update(values)
        write_json(state_path, state)

    update()
    due = start_mono + chain["offset_seconds"]
    while (delay := due - time.monotonic()) > 0:
        if stop.wait(min(1, delay)):
            update(status="cancelled", finished_at=now())
            return state
    if stop.is_set():
        update(status="cancelled", finished_at=now())
        return state
    update(status="running", started_at=now())
    print(f"[chain {chain['id']}] started; n={chain['workers']}; {len(chain['attempts'])} tasks sequential", flush=True)
    indexed = {a["directory"]: a for a in plan["attempts"]}
    evaluations = {}
    for index, directory in enumerate(chain["attempts"]):
        if stop.is_set():
            break
        attempt = indexed[directory]
        update(current_task=attempt["task"], current_attempt=directory, task_index=index + 1)
        print(f"[chain {chain['id']}] task {index + 1}/{len(chain['attempts'])}: {attempt['task']}", flush=True)
        try:
            Attempt(plan, prepared, attempt, stop=stop, egress_network=network,
                    network_subnets=chain.get("network_subnets", {}).get(directory)).run()
        except Exception as error:
            state["inference_errors"].append(dict(directory=directory, error_type=type(error).__name__))
            print(f"[chain {chain['id']}] inference failed: {directory}: {type(error).__name__}", flush=True)
        # An attempt whose submission was pinned at the deadline is graded, also when only its teardown
        # failed; a failed attempt keeps its partial submission ungraded.
        if attempt_state(run_dir / directory)[1] == "exported" and not stop.is_set():
            write_json(run_dir / directory / "evaluation-queue.json", dict(queued_at=now(), chain=chain["id"]))
            evaluations[evaluation_pool.submit(evaluate_all, run_dir, attempt_dirs={directory})] = directory
        update(tasks_finished=index + 1, evaluations_queued=len(evaluations))
        # Do not wait for grading here: the next task's setup/inference starts now.
    update(status="cancelled" if stop.is_set() else "inference_complete", inference_finished_at=now())
    for future in as_completed(evaluations):
        try:
            future.result()
        except Exception as error:
            state["evaluation_errors"].append(dict(directory=evaluations[future], error_type=type(error).__name__))
        update(evaluations_finished=sum(f.done() for f in evaluations))
    if not stop.is_set():
        update(status="complete_with_errors" if state["inference_errors"] or state["evaluation_errors"] else "complete",
               finished_at=now())
    print(f"[chain {chain['id']}] {state['status']}", flush=True)
    return state


def run_campaign(run_dir: Path, stagger_seconds: int = 300, evaluation_workers: int = 4,
                 recover_from: Path | None = None, chain_length: int = 5, rotate_repeats: bool = False):
    plan = load_plan(run_dir)
    check_skill_environment(plan["config"])
    if not plan["dataset_verified"]:
        raise ValueError("Campaign requires the pinned dataset download lock")
    prepared = load_prepared(run_dir, plan)
    check_credentials(Path(plan["config"]["model_env_file"]))
    if type(evaluation_workers) is not int or evaluation_workers < 1:
        raise ValueError("evaluation_workers must be positive")
    chains = build_chains(plan, stagger_seconds, chain_length, rotate_repeats)
    peak = sum(chain["workers"] for chain in chains)
    if peak > plan["config"]["max_active_workers"]:
        raise ValueError(f"The campaign starts every chain, {peak} workers at its peak, which exceeds "
                         f"max_active_workers={plan['config']['max_active_workers']}")
    if (run_dir / "campaign.json").exists() or any((run_dir / a["directory"] / "status.json").exists() for a in plan["attempts"]):
        raise ValueError("Refusing to restart an existing campaign or repeat attempted inference")
    recovery = validate_recovery(plan, recover_from, chain_length) if recover_from else None
    commands = Commands(plan["config"]["docker"])
    stop = threading.Event()
    results = []
    # A campaign with its own subnet pool cannot collide with another's subnets, so it takes its own lock.
    pool = plan["config"].get("subnet_pool")
    lock_name = ("agensh-deepswe-recovery-" + recovery['plan_sha256'] if recovery
                 else "agensh-deepswe-inference-" + pool.replace("/", "_") if pool
                 else "agensh-deepswe-inference")
    with stop_on_signals(stop), host_lock(lock_name, "Another DeepSWE inference job is running"):
        if recovery:
            recovery = validate_recovery(plan, recover_from, chain_length)
            write_json(recover_from / 'recovery.json', dict(
                run_dir=str(run_dir.resolve()), plan_sha256=plan['plan_sha256'],
                recorded_at=now(), parent=recovery))
        occupied = networks.occupied_subnets(commands)
        if recovery:
            # The original campaign's other chains go on while this one runs: the networks of their
            # later tasks do not exist yet, but their subnets are taken.
            occupied += reserved_subnets(recover_from)
        chains = allocate_subnets(chains, occupied, **({"pool": pool} if pool else {}))
        with egress_network(commands, run_dir, plan["plan_sha256"]) as network:
            start_mono = time.monotonic()
            started = datetime.datetime.now(datetime.timezone.utc)
            manifest = dict(schema_version=2, plan_sha256=plan["plan_sha256"], started_at=started.isoformat(),
                            stagger_seconds=stagger_seconds, chain_length=chain_length, rotate_repeats=rotate_repeats,
                            evaluation_workers=evaluation_workers,
                            peak_agent_workers=peak, egress_network=network,
                            model=plan["config"]["model"], reasoning_effort=plan["config"]["reasoning_effort"],
                            chains=[chain | dict(scheduled_at=(started + datetime.timedelta(seconds=chain["offset_seconds"])).isoformat())
                                    for chain in chains])
            if recovery:
                manifest['recovery_of'] = recovery
            write_json(run_dir / "campaign.json", manifest)
            for chain in manifest["chains"]:
                write_json(run_dir / "chains" / chain["id"] / "schedule.json", chain)
            print(f"[campaign] {len(chains)} chains; starts every {stagger_seconds}s; model={plan['config']['model']} effort={plan['config']['reasoning_effort']}", flush=True)
            with ThreadPoolExecutor(max_workers=evaluation_workers) as grading_pool, ThreadPoolExecutor(max_workers=len(chains)) as inference_pool:
                pending = {inference_pool.submit(execute_chain, plan, prepared, chain, grading_pool, stop,
                                                 network, start_mono): chain
                           for chain in chains}
                last_counts = None
                while pending:
                    done, _ = wait(pending, timeout=10, return_when=FIRST_COMPLETED)
                    for future in done:
                        chain = pending.pop(future)
                        try:
                            results.append(future.result())
                        except Exception as error:
                            value = dict(chain=chain["id"], status="failed", error_type=type(error).__name__, finished_at=now())
                            write_json(run_dir / "chains" / chain["id"] / "status.json", value)
                            results.append(value)
                    counts = Counter()
                    for chain in chains:
                        path = run_dir / "chains" / chain["id"] / "status.json"
                        counts[json.loads(path.read_text())["status"] if path.exists() else "scheduled"] += 1
                    write_json(run_dir / "campaign-status.json", dict(status="stopping" if stop.is_set() else "running",
                               updated_at=now(), chains=dict(counts), chains_finished=len(results), chains_total=len(chains)))
                    if dict(counts) != last_counts:
                        print("[campaign] " + json.dumps(dict(counts), sort_keys=True), flush=True)
                        last_counts = dict(counts)
                summarize(run_dir)
                errors = [r for r in results if r["status"] != "complete"]
                write_json(run_dir / "campaign-status.json", dict(
                    status="cancelled" if stop.is_set() else "complete_with_errors" if errors else "complete",
                    finished_at=now(), chains_finished=len(results), chains_total=len(chains),
                    chains_with_errors=[r["chain"] for r in errors]))
    if stop.is_set():
        raise InterruptedError("Campaign cancelled; pending chains were not launched")
    if any(result["status"] != "complete" for result in results):
        raise RuntimeError("Campaign finished with errors; inspect campaign-status.json")
