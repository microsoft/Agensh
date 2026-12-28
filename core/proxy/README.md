# Model proxy

A team on a user's system needs no proxy: its workers are the user's own harness, with the user's own
login. The one exception is Copilot with a model provider that the user added: where that provider then caches the
system prompt, or gets the pictures that Copilot else leaves out, the run starts the proxy beside the team
([`agensh/model_route.py`](../../agensh/model_route.py)). What the proxy is made for is a run whose team must not hold
the model credential: a benchmark's team works in one container, on a network with no other way out than the proxy,
unless its task has the Internet (a benchmark's runner starts both: [`tasks/common/host.py`](../../tasks/common/host.py)). The proxy holds the
gateway's credential, the harness in the team's container is pointed at the proxy, and the key a worker's
session sends names the worker and carries the run's own key, without which the proxy forwards nothing.

| File | Responsibility |
|---|---|
| `model_proxy.py` | Relays model HTTP traffic to `UPSTREAM`: replaces the workers' placeholder key with the gateway's credential, removes unsupported fields, applies the request limits, retries selected failures, streams `text/event-stream` incrementally over HTTP/1.1 chunked encoding (buffering `/responses` only for active Codex Code Mode `functions.exec`/`functions.wait` items; an event larger than 1 MiB is passed on in pieces, unchanged and in its place), can raise the Messages output limit, meters usage, and logs per-call usage and timing |
| `code_mode_limits.py` | Detects Codex Code Mode tool declarations (`has_code_mode_tools`), applies native Code Mode output defaults, and enforces the Codex tool-result UTF-8 byte ceiling |
| `usage_meter.py` | Parses Responses, Chat Completions, and Anthropic Messages usage (JSON and SSE) and records per-agent JSONL metering without prompt content; the team's token budget |

## What the proxy guarantees

- **The credential goes to the gateway only, for model calls only.** `UPSTREAM_AUTH_TOKEN` never
  enters the team's container. A request target must be an absolute path (anything else is answered
  `400 invalid_request_target` and forwarded nowhere), and a redirect is followed only within
  `UPSTREAM`'s own scheme, host and port; any other redirect is returned to the client. Only what a
  harness calls is forwarded: `POST` to a path ending in `/responses`, `/responses/compact`,
  `/chat/completions`, `/messages` or `/messages/count_tokens`, and `GET` of `/models`; a path with
  percent-encoding, an empty segment or `;` is refused like any other (`404`). A malformed or
  incomplete request body is refused, never forwarded cut short. The proxy asks the gateway for
  unencoded answers, so that it reads every answer it meters.
- **Its own run's calls only.** The proxy is on the team's network and on the one that reaches the
  gateway, where other containers and the host's users can connect to it. With `UPSTREAM_CLIENT_KEY`
  (the runner makes one for each run and gives it to the proxy and to the team's container alone) a
  request is forwarded only when its placeholder key carries it, `local-proxy-<worker>.<key>`; any other
  is answered `401`. Without the variable (a relay run by hand) every request is forwarded.
- **Headless workers.** Declarations of tools that ask a human (`UPSTREAM_DISABLED_TOOLS`, which the
  benchmark's runner sets) are removed from requests.
- **One answer first.** `model_proxy.py --ask <path> <body>` serves nothing: it sends one request through
  itself, with the run's settings, and prints the gateway's status. A benchmark's runner does this before a run.
- **Limits.** A benchmark's runner sets them from the pack's `output_tokens` and `tool_output_bytes`.
  `UPSTREAM_MAX_OUTPUT_TOKENS` caps the output limit a request asks for;
  `MESSAGES_MAX_TOKENS` raises the limit of Messages requests (Copilot sends 48,000 whatever it is
  configured with); `UPSTREAM_TOOL_OUTPUT_BYTES` bounds tool results in Messages requests and, for
  Codex, in Responses requests. Responses reasoning items and `reasoning.encrypted_content` are
  forwarded unless `UPSTREAM_STRIP_REASONING=1`. Response verbosity is injected only when
  `UPSTREAM_RESPONSE_VERBOSITY` is set. Codex's Code Mode returns `UPSTREAM_CODE_MODE_OUTPUT_TOKENS` of a
  result by default (else a quarter of `UPSTREAM_TOOL_OUTPUT_BYTES`).
- **A system prompt that can be cached.** The `instructions` of a `/responses` request go to the gateway as the first
  message of its input (role `developer`): a gateway may put the field behind the conversation, where no cache of
  prefixes holds it, and then bills it anew with every call. `UPSTREAM_KEEP_INSTRUCTIONS=1` leaves the field as it is.
- **What one gateway needs and another does not.** A benchmark's runner hands on `UPSTREAM_KEEP_INSTRUCTIONS`,
  `UPSTREAM_STRIP_REASONING`, `UPSTREAM_RESPONSE_VERBOSITY`, `UPSTREAM_CODE_MODE_OUTPUT_TOKENS`, `UPSTREAM_RETRY_ATTEMPTS` and
  `UPSTREAM_CONNECT_TIMEOUT_SECONDS` from its own environment, and records them (`proxy_options` in `run.json`).
- **Timeouts and retries.** A 600-second per-read / request timeout and a pre-send connect timeout
  (`UPSTREAM_CONNECT_TIMEOUT_SECONDS`, default 15). Retries (`UPSTREAM_RETRY_ATTEMPTS`, default 4)
  cover transient 429/5xx, connect timeouts and non-timeout transport errors, only before
  anything has been forwarded; a read or response timeout after connecting is never retried.
- **Metering.** Model calls are counted per agent (the placeholder key names it:
  `local-proxy-<worker>`, with the run's key after a dot where there is one, which the launcher gives
  each worker with `agensh start --worker-env`), in
  memory (`GET /usage`, with the budget's `limit`) and, with `UPSTREAM_USAGE_LOG`, in a JSONL ledger.
  `input_tokens` is every input token of a call in each API (for Messages, which report cache reads
  and writes apart, their sum; `cached_input_tokens` and `cache_creation_input_tokens` say how many
  were read from or written to the cache). With `UPSTREAM_MAX_MODEL_TOKENS` the team has a token
  budget of input plus output tokens: at the limit a model request is answered
  `429 budget_exhausted`, and the `token_budget` skill, in a run that has it (and knows where the
  proxy reports its count: `agensh start --usage-url`), ends the run. The limit is looked at when a
  request comes and a call is counted when it ends, so the calls that are under way when it is
  reached are still served: a team can go past the budget by what its workers' calls at that moment
  use. A model request's body is read
  as JSON whatever its `Content-Type` says, and one the proxy cannot apply its limits to is refused.
- **The model route.** Only a proxy started with `UPSTREAM_RAW_ROUTES` has `/raw` and `/raw-final`
  (the benchmarks' runners do not set it). Requests under `/raw` are forwarded unchanged
  apart from the credential and the encoding asked for (and may also ask for embeddings), and are
  metered and budgeted like the others; their streams are neither merged nor paced. `/raw-final` is
  the final evaluation's route: only while the runner has opened it (the file
  `UPSTREAM_FINAL_OPEN_FILE` exists) are its requests labelled `final-evaluation` and left out of the
  budget; that label cannot be claimed by a key.

## Running it by hand

A gateway that listens only on the host's loopback interface cannot be reached from containers.
Run the proxy on the Docker bridge address as a relay, without a credential, and point the
experiment's upstream at it:

```bash
UPSTREAM=http://127.0.0.1:8000 LISTEN_HOST=172.17.0.1 LISTEN_PORT=8000 \
UPSTREAM_RETRY_ATTEMPTS=1 python3 core/proxy/model_proxy.py
```
