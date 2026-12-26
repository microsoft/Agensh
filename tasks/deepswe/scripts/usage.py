"""Token usage and cost of an attempt, from the harnesses' own session logs and the model proxy's log."""

from __future__ import annotations

import importlib.metadata
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import statistics
import tarfile


def sum_known(values):
    return None if not values or any(type(v) not in (int, float) or not math.isfinite(v) for v in values) else sum(values)


def mean_known(values):
    return None if not values or any(v is None for v in values) else statistics.mean(values)


def price_call(model, usage, prices=None):
    # Token classes and per-call pricing policy for Copilot/Claude/Codex usage records.
    # Use the locked local cost map, never fetch a changing price list during reporting; a model it does not
    # list is priced by the run configuration's `prices`, when it has them.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm
    # A record comes from a worker's own session log: one that names no model or counts no tokens has no price.
    counts = [usage.get(key) for key in ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")]
    if not isinstance(model, str) or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                                         for value in counts):
        return None
    name = model.rsplit("/", 1)[-1]
    # The map names some models only with their provider's prefix (anthropic.claude-opus-5-5).
    names = (name, name.replace(".", "-"))
    priced = next((key for key in (*names, *(f"{prefix}.{n}" for prefix in ("anthropic", "openai") for n in names))
                   if key in litellm.model_cost), None)
    if priced is None:
        if not prices:
            return None
        # inputTokens counts every input token, those read from and written to the cache too.
        fresh = max(usage["inputTokens"] - usage["cacheReadTokens"] - usage["cacheWriteTokens"], 0)
        return (fresh * prices["input"] + usage["cacheReadTokens"] * prices["cached_input"]
                + usage["cacheWriteTokens"] * prices["cache_write"] + usage["outputTokens"] * prices["output"]) / 1e6
    try:
        return float(sum(litellm.cost_per_token(
            model=priced, prompt_tokens=usage["inputTokens"], completion_tokens=usage["outputTokens"],
            cache_read_input_tokens=usage["cacheReadTokens"], cache_creation_input_tokens=usage["cacheWriteTokens"])))
    except Exception:
        # Whatever the price map makes of the call, an unknown price is not a failed teardown.
        return None


def count(value) -> int:
    """A token count a log reports, 0 for what is not one."""
    return value if type(value) is int and value >= 0 else 0


def is_session_log(name: str) -> bool:
    """Whether an archive member is a Copilot, Claude Code or Codex session log."""
    name = "/" + name
    return name.endswith(".jsonl") and ("/.copilot/session-state/" in name or "/.claude/projects/" in name
                                        or "/.codex/sessions/" in name)


def session_calls(path: Path) -> dict:
    """The usage of each completed model call, in Copilot's token classes: Copilot's usage records and
    Claude Code's assistant messages, keyed by message id, and Codex's token counts, by line."""
    calls = {}
    with tarfile.open(path) as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith(".jsonl"):
                continue
            stream = archive.extractfile(member)
            codex_total = None
            for index, line in enumerate(stream):
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    continue  # a line that is no record: the teardown goes on
                payload = event.get("payload") if event.get("type") == "event_msg" else None
                if isinstance(payload, dict) and payload.get("type") == "token_count":
                    # Codex reports each model call's usage after it; a repeat with an unchanged total is no call.
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    totals = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                    last, total = info.get("last_token_usage"), totals.get("total_tokens")
                    if isinstance(last, dict) and total != codex_total:
                        codex_total = total
                        calls[f"{member.name}:{index}"] = dict(
                            inputTokens=count(last.get("input_tokens")), outputTokens=count(last.get("output_tokens")),
                            cacheReadTokens=count(last.get("cached_input_tokens")),
                            cacheWriteTokens=count(last.get("cache_write_input_tokens")))
                    continue
                message = event.get("message") if event.get("type") == "assistant" else None
                if (isinstance(message, dict) and isinstance(message.get("usage"), dict)
                        and isinstance(message.get("id"), str) and message["id"]):
                    # A message's content blocks are separate lines; the last carries its whole output.
                    reported = message["usage"]
                    read = count(reported.get("cache_read_input_tokens"))
                    write = count(reported.get("cache_creation_input_tokens"))
                    # Priced as the configured model: the reply names the gateway's model.
                    usage = dict(inputTokens=count(reported.get("input_tokens")) + read + write,
                                 outputTokens=count(reported.get("output_tokens")), cacheReadTokens=read,
                                 cacheWriteTokens=write)
                    if usage["outputTokens"] >= calls.get(message["id"], {}).get("outputTokens", -1):
                        calls[message["id"]] = usage
                    continue
                if event.get("type") != "session.usage_record":
                    continue
                data = event.get("data")
                usage = data.get("usage") if isinstance(data, dict) else None
                if not isinstance(usage, dict):
                    continue
                accounting = usage.get("accounting") if isinstance(usage.get("accounting"), dict) else {}
                key = accounting.get("usageId")
                calls[key if isinstance(key, str) and key else f"{member.name}:{index}"] = usage
    return calls


# The request id is the caller's address and port, then a number: [proxy 10.0.0.3:41836#9220].
PROXY_USAGE = re.compile(r"\[proxy ([^\]:]*)[^\]]*\] usage (\{.*\})\s*$")


def proxy_calls(path: Path) -> dict:
    """What the gateway reported for each streamed call in the egress proxy log, keyed
    by message id, in the token classes of Copilot's records, with the caller's address.
    A call that failed part-way reports only the output it counted before failing."""
    calls = {}
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        match = PROXY_USAGE.search(line)
        try:
            value = json.loads(match[2]) if match else None
            reported = value["usage"]
            read, write = reported.get("cache_read_input_tokens") or 0, reported.get("cache_creation_input_tokens") or 0
            # Copilot's inputTokens include the cached ones.
            calls[value["id"]] = dict(inputTokens=reported["input_tokens"] + read + write,
                                      outputTokens=reported["output_tokens"], cacheReadTokens=read,
                                      cacheWriteTokens=write, ended=value.get("ended"), client=match[1])
        except (TypeError, KeyError, json.JSONDecodeError):
            continue
    return calls


def usage_summary(calls: dict, model: str, prices=None):
    values = list(calls.values())
    return dict(calls=len(values), input_tokens=sum_known([u.get("inputTokens") for u in values]),
                cache_read_tokens=sum_known([u.get("cacheReadTokens") for u in values]),
                cache_write_tokens=sum_known([u.get("cacheWriteTokens") for u in values]),
                output_tokens=sum_known([u.get("outputTokens") for u in values]),
                cost_usd=sum_known([price_call(u.get("model") or model, u, prices) for u in values]),
                pricing="litellm " + importlib.metadata.version("litellm")
                + (", run configuration's prices for models it does not list" if prices else ""))


def unrecorded_usage(recorded, proxy_log: Path, model: str, skills=(), prices=None):
    """Calls the egress proxy relayed that no session recorded: a harness records no usage
    for a call that failed part-way and was retried. Those from the `skills` subnets (the
    network of the agents of harness skills) are the skills' usage, the rest the proxy's;
    one entry for each source with calls."""
    networks = [ipaddress.ip_network(subnet) for subnet in skills if subnet]

    def source(client):
        try:
            address = ipaddress.ip_address(client)
        except ValueError:
            return "egress-proxy"
        return "skills" if any(address in network for network in networks) else "egress-proxy"
    groups = {}
    for key, usage in proxy_calls(proxy_log).items():
        if key not in recorded:
            groups.setdefault(source(usage["client"]), {})[key] = usage
    return [dict(usage_summary(calls, model, prices), source=name, unrecorded=True,
                 failed_calls=sum(usage["ended"] != "message_stop" for usage in calls.values()))
            for name, calls in sorted(groups.items())]


def skill_sessions(directory: Path, destination: Path) -> None:
    """The session logs of the agents that harness skills ran, as one tar: each agent's saved state
    (runs/<run>/<agent>/trajectory.tar, the bridge's shutdown archive) holds its harness's logs."""
    with tarfile.open(destination, "w") as out:
        for saved in sorted(directory.glob("runs/*/*/trajectory.tar")):
            try:
                with tarfile.open(saved) as outer:
                    for item in outer:
                        if not (item.isfile() and item.name.endswith("/state.tar.gz")):
                            continue
                        with tarfile.open(fileobj=outer.extractfile(item)) as state:
                            for member in state:
                                if member.isfile() and is_session_log(member.name):
                                    data = state.extractfile(member)
                                    member.name = f"{saved.parent.parent.name}/{saved.parent.name}/{member.name}"
                                    out.addfile(member, data)
            except (OSError, tarfile.TarError):
                continue


# A team worker's sessions are in its generations' archives: the bridge archives and clears HOME when
# a worker retires and at shutdown. Run in a helper container, this streams their session logs as one tar.
SESSION_ARCHIVES = r"""import sys, tarfile
from pathlib import Path
out = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
for state in sorted(Path(sys.argv[1]).glob("*/state.tar.gz")):
    with tarfile.open(state) as archive:
        for member in archive:
            name = "/" + member.name
            if (member.isfile() and name.endswith(".jsonl")
                    and ("/.copilot/session-state/" in name or "/.claude/projects/" in name
                         or "/.codex/sessions/" in name)):
                data = archive.extractfile(member)
                member.name = state.parent.name + "/" + member.name
                out.addfile(member, data)
out.close()
"""
