# Atomic specialist construction

This opt-in workflow produces file proposals and proof receipts from a reviewed specification. It is designed for small, trusted, offline workspaces. Start with the [Python and SQLite fixture](../../examples/atomic/spec.yaml). The two independent tasks create an API and a database initialisation script. The final check opens an in-memory database and calls the API.

## Run the fixture

Use the repository development environment and the OPA executable specified in CI. From the repository root, run the following commands. Choose an output directory outside the input snapshot.

```sh
python -m vad.orchestrator.cli_orchestrator specialists
python -m vad.specialists.operator examples/atomic/input examples/atomic/eip.yaml examples/atomic/proof.json examples/atomic/spec.yaml planning_artifacts/sample
python -m vad.specialists.operator examples/atomic/input examples/atomic/eip.yaml examples/atomic/proof.json examples/atomic/spec.yaml planning_artifacts/sample --execute --audit
python -m vad.orchestrator.cli_orchestrator specialists --report planning_artifacts/sample/RUN_ID/report.json
```

Substitute the printed run directory for RUN_ID. Planning prints admitted graph nodes. Execution writes a live report, a legacy seven-column implementation tracker and an append-only SkillLedger. The operator view excludes proposed file contents and raw verifier output. It includes dependencies, coverage, active worker, attempts, failure reason, selected version, effort, target, resource usage, receipt hashes and policy outcome. An exit code of one can indicate a failed proof or pending governance. Inspect the decision before proceeding.

The report contains source proposals, verification output and local paths. Treat it as project-confidential. Supply a small input directory that excludes secrets and generated content. The default snapshot verifier runs approved commands in a copied directory. It does not provide an OS security boundary. Use the existing hardened Docker verifier for untrusted execution. Supply only trusted proof plans and runner adapters. Never accept changes to the verification harness from the builder.

With `--audit`, verified delivery replays the full proof plan on the assembled snapshot. Inspect `delivery.json` for the release decision, effort, token evidence and audit result. The fixture creates a one-run Ed25519 signer and writes only the public key. For an operator-controlled identity pass a configured VerifiedDeliveryWorkflow to `vad.specialists.delivery.deliver`. A successful fixture decision authorises no deployment. Without `--audit`, the decision in report.json is a preliminary policy check.

## Author a build

For a first draft, call `vad.specialists.intake.draft(root, ask, paths, name)`. It uses VAD ask assessment, produces one edit per requested target and separates unit and property checks from integration obligations. For example, “The validation module must accept the inclusive integer range [-1, 2]” can generate a rule for rule.py. Range templates assume integer inputs. Review all generated scope, commands and dependencies. Other asks need explicit edits or a registered runner. Drafting alone does not approve intent.


1. Set the EIP to ready with an empty open_questions list. Generate its ProofPlan using vad.proof.mapper.map_proofs. Pin reviewed commands to each obligation. Declare executables in tool_permissions. The CLI checks readiness and the planner validates the EIP digest and DoR. A caller using the Python API must enforce readiness before constructing the EIP model.
2. Give each requirement an uppercase ID, existing and expected behaviour, acceptance criteria and one or more exact relative file edits. Describe interfaces, data contracts and constraints where relevant. Supply security, performance and operations requirements and integration-only proof IDs at specification level. Translate each constraint into an executable obligation. The reviewed edit list defines the decomposition boundary. Keep proof scripts, test discovery files, dependencies of the verifier and configuration outside the editable scope. Hidden, linked, private-key and verifier-excluded paths cannot be build targets.
3. Each task ID combines the requirement ID and one-based edit index, such as R-1. Use needs for semantic, build, infrastructure and operational prerequisites. Use consumes to map prerequisite task IDs to their declared output type. File conflicts produce ordering edges. Compatible replacements on one file can share a verification step. Plan.invalidated compares contract fingerprints and propagates changes through the graph. Rebuilding starts from a new snapshot and retains earlier reports.
4. For edit, supply before and after for a unique replacement or after to create a file. Existing matching output selects reuse. A failed proof releases no downstream work. For range, provide rule with integer minimum and maximum. For health, provide container with image, port and health_path, and an authorised target with a rollback plan. Target identity must occur in the specification's targets list.
5. Review the tracker and report. Only staged prerequisites with valid receipts unlock further construction. Integration replays the full proof plan and evaluates freshness and release policy. A simulated policy decision never applies a patch, changes an operator state or publishes a release. Use [verified delivery](../verified-delivery-flow.md) with the configured review and release gates. The measured diff determines final effort. The initial plan estimate remains in planned_mees.

Example edit for a new Python module

```yaml
path: validation.py
language: python
operation: range
rule: {minimum: 0, maximum: 100}
proofs: [bounds]
```

## Allocation and recovery

The catalog is generated from typed Pydantic contracts. Inspect Capability.model_json_schema(), Specification.model_json_schema() and Report.model_json_schema() for the wire formats. Catalog integrity includes the implementation and all generated manifests. Changes to the candidate pin require fixture and independent review. Registry.load_manifest requires both a trusted pin and a matching VAD IntegrityRegistry entry. A pin does not authorise a new execution implementation.

The planner filters by scope, domain, version, runtime, proof kind, risk, assurance, allowed tools and budget. It prefers reuse and then ranks by estimated time, spend, tokens, first-pass results, rework and observed integration failures. Estimates are heuristics. Existing MEES penalties and policy tiers remain intact. No mandatory proof is dropped to save time.

For agent execution, pass a mapping from small, advanced, native or general to a trusted BaseRunnerAdapter factory in build(..., runners=...). Register a compatible manifest for nonzero spend and any permitted tools. Each adapter receives a RunnerTaskSpec and must return a RunResult whose output is a JSON object mapping exactly one relative path to complete UTF-8 file contents. The scratch directory must stay empty. The runner owns process isolation and hard timeouts. Use retries to opt into bounded reassignment. The coordinator reissues a TaskLease, checks fencing and expiration, and records attempted spend. It cannot kill a hung adapter. The CLI persists leases and checkpoints in control.db beside attempts.jsonl. To retry after interruption use the same inputs and output directory with `--execute --resume RUN_ID --retries 1`. Retain the entire directory. A resumed build reconciles prior ledger entries with issued fences, validates staged evidence and rechecks upstream receipts. Missing usage records, expired evidence, drift and already decided deliveries require investigation and a new run. An active grant must expire before reassignment. A process timeout fences late responses. Provide an adapter with process termination and spend controls for external calls.

For a remote adapter, supply a RemoteRunner factory with an existing RemoteWorkerCoordinator, registered worker ID, operator intent reference and authenticated transport callback. The callback receives the dispatch session, request.json payload and timeout. Return a RemoteExecutionReceipt and result.json bytes matching its manifest. The coordinator checks identity, manifests and fences. The fixture exercises this boundary in memory. The operator supplies transport, isolation and host authentication.

Pass an existing LearningLoopPublisher as publisher to emit a verification failure fact and a proposed lesson after failed integration. The ordinary memory review process controls promotion. No provider or model connection is required by the test suite.

## Coverage and limits

| Area | Supported here | Remaining boundary |
|---|---|---|
| Languages | Python, JS, TS, Go, Rust, PHP and SQL range templates and scoped edits | Language toolchains and framework versions need project proofs. FastAPI, Laravel and React fixtures exercise bounded source edits. |
| Infrastructure | Infrastructure and operations policy packs, named targets, ordered platform selection, Compose, Kubernetes, AWS ECS Fargate, Cloud Run and Azure Container Apps health templates | Other domain operations accept reviewed content. Validate manifests against the target project. No cloud provisioning or live rollback. |
| Workers | Thread pool, durable control-plane leases, checkpoints and remote receipt validation | Single coordinator per local run. External transport and sandbox are operator supplied. |
| Assurance | Independent checks, freshness, signed delivery replay and release evaluation | Built-ins support up to medium risk and A2. Higher assurance must go through verified delivery. |
| Learning | Per-version metrics and candidate lessons | No automatic promotion, external memory writes by default or learned cost model. |

Run `python -m examples.verify_specialist_languages` with Python, Node with TypeScript support, PHP, Go and Rust on PATH to check generated boundary behaviour. SQLite comes from Python. Run `python -m pytest tests/test_specialists.py` for fixtures and `python -m examples.specialist_benchmark --output planning_artifacts/benchmark` for the matched comparison. See [measured results](../specialist-benchmark.md).
