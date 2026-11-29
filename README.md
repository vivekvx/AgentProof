# AgentProof

AgentProof shows whether a tool-using customer-support agent produced the
right business outcome. It checks simulated order state and the recorded
effects of tool calls, so a successful-looking reply cannot hide a duplicate
cancellation, a forbidden action, or an incomplete run.

## Who should use it

Agent developers and evaluation engineers who want a repeatable, local check
of an agent's behavior before connecting it to real customer systems.

## What the developer preview supports

- Stateful scenarios for order status, cancellation, refunds, and address changes.
- External agents over HTTP/JSON, with credentials scoped to one trial.
- Deterministic evaluation of task outcomes, permissions, approval rules, and side effects.
- Simulated tool faults, including a timeout after a business change commits.
- Paired evaluation comparisons, authorized evidence downloads, and offline verification and replay.
- A single-tenant dashboard and execution stack on a trusted local machine.

See the [proposed v0.1.0 release notes](RELEASE-NOTES.md) and
[preview acceptance checklist](PLAN.md#v010-developer-preview-acceptance).

## Install locally

You need Git, Docker with the Compose plugin, OpenSSL, and curl. Start Docker
first. Clone into a directory the Docker engine can bind mount. For a VM-based
engine such as Colima, use a directory shared with the VM.
The loopback ports are 5173, 8080, 55432, 7233, 8233, 16686, 4318, and 4320.
Run one stack at a time on a machine with limited Docker memory. Use the
[isolated port configuration](REFERENCE.md#reliability-and-container-verification)
if you already have a stack on the default ports.

From a fresh checkout:

```sh
git clone https://github.com/vivekvx/AgentProof.git
cd AgentProof
umask 077
cp .env.example .env
printf 'AGENTPROOF_API_TOKEN=%s\n' "$(openssl rand -hex 32)" >> .env
mkdir -p .local/agents
cp examples/external-agent.v1.json .local/agents/my-http-agent.v1.json
docker compose up -d --build --wait
```

Open the [dashboard](http://127.0.0.1:5173). Check the API with the same local
operator token that the dashboard proxy uses:

```sh
set -a; . ./.env; set +a
curl -fsS -H "Authorization: Bearer $AGENTPROOF_API_TOKEN" \
  http://127.0.0.1:8080/healthz
```

The response should contain `"status":"ok"`. Use `docker compose stop` and
`docker compose up -d --wait` to stop and resume the stack with its data.
Avoid volume-removal commands. Keep `.env` private.

If Docker reports a missing bind source under `infra/`, confirm the checkout
contains that file and the active Docker context can see the checkout path.
With Colima, move the checkout to a directory shared with the VM and try
again. If a loopback port is in use, use the isolated port configuration above.

## Connect an agent

The example profile registers **My independent HTTP agent**. For your own
client, copy the profile with a new ID and use the filename `<id>.v1.json`.
The profile describes the agent and its session limits. Keep keys and tokens
out of it. The API and worker mount the profile directory read-only.

Run the agent as a separate process. Give it only the issued task envelope
and trial credential. If it loses a tool response in transport, replay it
using the same operation ID and identical request. For an uncertain business
outcome, read the state before deciding whether a new operation is safe.
See the [external-agent protocol](REFERENCE.md#external-agents) and
[standalone Python example](examples/independent_http_agent.py).

## Run an evaluation

1. In **Benchmarks**, choose customer-support dataset v5, **My independent HTTP agent**, and the development split. Select only `cs-016` and run one trial.
2. Wait for the worker to start the trial. In the trial table, select **Issue session** and save the JSON envelope to a private file outside the checkout. If the worker is still opening the session, wait for progress and try **Issue session** again.
3. Run your agent with that envelope. For the included example, use Python 3.12 or newer:

   ```sh
   AGENTPROOF_EXTERNAL_BASE_URL=http://127.0.0.1:8080 \
     python3 examples/independent_http_agent.py < /path/to/private/session.json
   ```

4. Open **Inspect** to see the verdict, assertions, final order state, and tool events.

### Reproduce a defect and its correction

Run this from the repository root with the fresh local stack above. Install
[uv](https://docs.astral.sh/uv/getting-started/installation/) and use the locked
Python dependencies. The command restarts the local API and worker once.

```sh
set -a; . ./.env; set +a
uv sync --project engine --frozen --no-dev
uv run --project engine --frozen --no-dev python scripts/verify_self_hosted_preview.py \
  --compose-project agentproof
```

The demo selects `cs-016`, whose first cancellation commits before the
simulator returns a timeout. The defective client submits a fresh cancellation.
In **Inspect**, find the timeout event and the second cancellation effect.
The corrected client reads the order after the timeout and completes when it
confirms the cancellation. The demo also cancels an unfinished session to
exercise incomplete evidence. It prints the three evaluation and trial IDs,
the observed counts, the database-backed comparison path, and the downloaded
bundle paths. Use **Compare evaluations** with the defective run as baseline
and the corrected run as candidate to inspect the pair.

## Understand and verify results

- **PASS** means the trusted evidence satisfies the scenario's checks.
- **FAIL** means the evaluator found a confirmed task or policy failure. Inspect final state, events, and recorded effects to see what happened.
- **INDETERMINATE** means there is insufficient evidence for a definitive verdict. Inspect the failure category before attributing it to the agent.

The dashboard offers **Download trial** and **Download verifiable scorecard**
for completed results with current provenance. The demo checks that downloads
require authorization and keeps both trial bundles in a private temporary
directory. From a matching checkout with the locked dependencies installed,
use the printed path to check either bundle without a running stack:

```sh
bundle=/path/from/demo/output.json
uv run --project engine --frozen --no-dev python -m agentproof.bundle verify "$bundle"
uv run --project engine --frozen --no-dev python -m agentproof.bundle replay "$bundle"
```

Verification checks the bundle's integrity and provenance. Replay recalculates
the evaluator result from recorded evidence. See the
[bundle reference](REFERENCE.md#execution-provenance-and-offline-replay) for
aggregate scorecards and older evidence.

## Architecture

The React dashboard uses the Go API to create and inspect evaluations.
Temporal runs the evaluation workflow in the Python worker. The broker checks
tool permissions and the simulator records scoped state, effects, and tool
events in PostgreSQL. The deterministic evaluator reads those records.
OpenTelemetry and Jaeger expose execution traces. Versioned contracts pin the
scenarios, tools, and evaluator used for a run.

## Known limitations

- Keep services on loopback and run only trusted processes on the host and Compose network. The local operator token and the dashboard proxy can access every local run. Keep session envelopes and evidence private.
- The evaluator covers the published scenario and assertion sets. Results describe those cases and their recorded evidence. Replay reproduces the verdict from evidence, and model generation remains outside replay.
- The preview uses a trusted single-tenant host and synthetic fixtures. Public hosting, production operations, and independent developer validation remain open.
- The proposed preview scope omits the matched live Groq study. The documented workflow uses offline agents and requires no provider credentials.

For [full regression commands](REFERENCE.md#verify),
[local operations](REFERENCE.md#local-operations-and-t18-boundaries), and the
[independent developer pilot](REFERENCE.md#independent-developer-pilot-procedure),
see the technical reference.

See [Contributing](CONTRIBUTING.md) for test setup and bug reports.

## License

AgentProof first-party code, synthetic benchmark assets, examples, and
documentation are available under the [MIT License](LICENSE). Third-party
material retains its own terms; see [third-party notices](THIRD-PARTY-NOTICES.md).
