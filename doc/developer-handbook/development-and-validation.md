# Development and validation

Use repository-relative commands. Do not put user-specific absolute paths in PR evidence.

## Expected environments

| Environment | Expectation | Individually auditable command |
|---|---|---|
| Source checkout | Root transitional packages and `src/cacheroute` foundations import with test bootstrap paths where needed. | `python3 -m pytest -q -s test/test_source_checkout_imports.py` |
| Compile check | Python sources in `src` and `test` compile without syntax errors. | `python3 -m compileall -q src test` |
| Focused package governance | Explicit package lists, repository-only namespaces, and source bootstraps remain reviewable. | `python3 -m pytest -q test/test_repository_governance.py test/test_namespace_layout.py` |
| Editable install | The configured package set remains importable from an editable installation without changing package discovery. | `python3 -m pip install -e . --no-deps` followed by `python3 -m pytest -q test/test_namespace_layout.py` |
| Wheel build | The project builds a wheel from the checked-out source without build isolation when `build` is installed. | `python3 -m build --no-isolation` |
| Non-network clean wheel | Runtime packages install from the built wheel without dependency resolution or source checkout leakage. | `python3 -m pytest -q -s test/test_wheel_install.py -m "not network"` |
| Full isolated wheel | Declared dependencies install in a clean venv when a package index or local wheelhouse is available. | `CACHEROUTE_RUN_NETWORK_TESTS=1 python3 -m pytest -q -s test/test_wheel_install.py` |
| Offline full isolated wheel | The network-marked wheel test can use a local wheelhouse instead of indexes. | `CACHEROUTE_RUN_NETWORK_TESTS=1 CACHEROUTE_TEST_WHEELHOUSE="$PWD/wheelhouse" python3 -m pytest -q -s test/test_wheel_install.py` |
| Observability contracts | Current trace models, propagation, startup, and Proxy projection behavior remain valid. | `python3 -m pytest -q test/observability` |
| Contract foundations | KDN/Gateway v1 contracts and migration shims preserve object identity and validation. | `python3 -m pytest -q test/test_contract_foundation.py test/test_contract_service_migration.py` |
| Diff hygiene | The final diff has no whitespace errors. | `git diff --check "$(git merge-base origin/main HEAD)" HEAD` |

## Required final-head checklist

```bash
python3 -m compileall -q src test
python3 -m pytest -q test/test_documentation_governance.py
python3 -m pytest -q test/test_repository_governance.py
python3 -m pytest -q test/test_namespace_layout.py
python3 -m pytest -q -s test/test_source_checkout_imports.py
python3 -m pytest -q -s test/test_wheel_install.py -m "not network"
python3 -m pytest -q test/observability
python3 -m pytest -q test/test_contract_foundation.py
python3 -m pytest -q test/test_contract_service_migration.py
python3 -m build --no-isolation
git diff --check "$(git merge-base origin/main HEAD)" HEAD
```

When network or a complete local wheelhouse is available, also run:

```bash
CACHEROUTE_RUN_NETWORK_TESTS=1 python3 -m pytest -q -s test/test_wheel_install.py
```

For an offline local wheelhouse, use:

```bash
CACHEROUTE_RUN_NETWORK_TESTS=1 CACHEROUTE_TEST_WHEELHOUSE="$PWD/wheelhouse" python3 -m pytest -q -s test/test_wheel_install.py
```

## Result reporting vocabulary

Record PASSED, FAILED, ERROR, SKIPPED, DESELECTED, NOT RUN, and ENVIRONMENT-BLOCKED separately. Warnings are separate from pass/fail status. An environment-blocked command must never be reported as passed because it did not validate the intended behavior.

## Required PR evidence

Include head SHA, base SHA, changed files, chapter-by-chapter summary, source-of-truth decisions, status classifications, root README changes, runtime/API/dependency/package-discovery confirmations, exact test results, wheel filename/size/SHA-256 when built, network test status, known baseline limitations, and handbook impact.


### KVBackfill choice pilot (experimental branch)

Run `python3 -m unittest discover -s test -p 'test_kvbackfill*.py'` offline. The optional GPU pilot in `scripts/kvbackfill_choice.py` shares the isolated cache test stack. See the [experiment plan](../../docs/KVBackfill_plan.md) for frozen profile checks, smoke runs, repeated trials and interpretation of candidate availability.

For the bounded-window pilot add `--wait-ms 5 --seed 46` to the choice runner. Use `--check` for profile validation without inference. The same [experiment plan](../../docs/KVBackfill_plan.md) describes the six comparison arms and timer measurements.

The optional `scripts/kvbackfill_adapt.py` runner accepts the frozen post profile and `--check` for offline validation. See the [experiment plan](../../docs/KVBackfill_plan.md) for the eight workload cells and paired scoring. Use an isolated idle test stack for measured runs.

Use `--pair-margin-ms 17.5 --seed 50` on the adaptation runner for the two-policy head-slack comparison described in the [experiment plan](../../docs/KVBackfill_plan.md). Omit the margin option for the original six arms.

Use `scripts/kvbackfill_formal.py` with the frozen post profile and `--check` to validate the formal plan without inference. See the [experiment protocol](../../docs/KVBackfill_plan.md) for the isolated stack, seeds, smoke runs and output metrics.

For read-only verification of the three frozen runs use `python3 scripts/kvbackfill_review.py` from the repository root. See the [experiment plan](../../docs/KVBackfill_plan.md) for required artifacts and interpretation limits. The existing offline unit test command covers the reviewer checks.

The separate `scripts/kvbackfill_supplement.py` runner supports `--check` and `--smoke-only`. See the [experiment plan](../../docs/KVBackfill_plan.md) for isolated stack requirements, timer-only comparisons and per-length metrics.
