# Contributing

## How to help

Please open an issue. I do not take pull requests from outside: I write and test
each change myself. This is safer for the people who run this code.

A good issue has:

- What you did, what you expected, and what happened.
- The version, the system, and the provider or model.
- Steps or a small script that shows the fault, if you can.

A patch or an idea for a fix in the issue is welcome, but it is not necessary.
When I use it, I name you in the commit.

The rest of this page is for work on the code itself, also in your own fork.

## Local Checks

```bash
python -m unittest discover -s tests -v
python -m puppetmaster doctor
python -m puppetmaster run "Contributor smoke test" --config examples/enterprise-workflow.json
python -m puppetmaster crash-demo
```

CI Windows shards unittest with `UNITTEST_SHARD` via `python -m tests.ci_shard`; the local full suite stays `python -m unittest discover -s tests -v`.

## Patch Expectations

- Keep worker outputs structured.
- Add tests for runtime, store, adapter, or CLI behavior changes.
- Do not commit secrets, local state, or generated lock files.
- Prefer dry-run examples for provider-backed agents.

## Commit Style

Use concise imperative messages, for example `Harden worker failure handling`.
