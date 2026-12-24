# Offline specialist benchmark

On Windows with Python 3.12.14, all 24 scripted general runs and all 24 specialist runs passed. Both paths succeeded on the first attempt in 21 of 24 runs. The three recovery runs on each path included an intentional disconnection. Specialist execution took longer in every category. These measurements support keeping the workflow opt-in and combining edits with identical proofs where safe.

The table shows median elapsed seconds over three repetitions per path. Paired columns give general then specialist values. Verification time sums subprocess durations, which can overlap. Changed files were identical on both paths.

| Workload | General | Specialist | Verification seconds | Attempts | Files |
|---|---:|---:|---:|---:|---:|
| Bug fix | 0.188 | 0.321 | 0.172 / 0.273 | 1 / 1 | 1 |
| Extend function | 0.178 | 0.304 | 0.164 / 0.249 | 1 / 1 | 1 |
| Multi-file | 0.272 | 0.499 | 0.250 / 0.417 | 1 / 2 | 2 |
| Python and TypeScript | 0.266 | 0.390 | 0.247 / 0.410 | 1 / 2 | 2 |
| API and SQLite | 0.269 | 0.399 | 0.248 / 0.416 | 1 / 2 | 2 |
| Compose configuration | 0.192 | 0.303 | 0.180 / 0.258 | 1 / 1 | 1 |
| Disconnect and retry | 0.180 | 0.297 | 0.165 / 0.246 | 2 / 2 | 1 |
| Reuse verified code | 0.178 | 0.299 | 0.163 / 0.251 | 1 / 1 | 0 |

## Interpretation

The [benchmark](../examples/specialist_benchmark.py) alternates order and creates a fresh workspace per run. Both sides receive the same EIP digest, accepted output and final commands. The baseline uses a scripted VAD BaseRunnerAdapter with the expected answer, isolated final verification and the release engine. Specialist execution adds registry lookup, planning, task verification and ledger writes. Reuse still incurs verification. All runs covered all mapped obligations and produced an allowing low-risk fixture decision. No integration failed or required manual intervention.

Both paths used zero billed tokens and zero provider spend. CPU and electricity costs were not priced. Changed output lines measure size only. The benchmark does not establish a difference in cyclomatic complexity, real-model quality or production cost. It excludes requirement authoring, remote workers, external approvals, attestation and deployment. A concurrent regression run and process startup can affect timings. The benchmark aborts on unexpected failure. Treat these small samples as a local overhead measurement.

Reproduce with `python -m examples.specialist_benchmark --runs 3 --output planning_artifacts/benchmark`. The JSON includes raw measurements and EIP digests. The first specialist run for each case also writes a report.
