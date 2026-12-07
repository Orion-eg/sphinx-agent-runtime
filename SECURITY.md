# Security policy

## Supported versions

Only the current release candidate is supported. Security fixes land on the
candidate, with a test that fails without the fix.

| Version | Supported |
| --- | --- |
| 0.2.0rc5 (current release candidate) | yes |
| 0.2.0rc4 and earlier | no - superseded by the current release candidate |

## Reporting a vulnerability

Report it privately through GitHub's private vulnerability reporting: open the
repository's **Security** tab, choose **Report a vulnerability**, and fill in the
advisory form. Only the maintainers can see it. Please include:

- what you ran, and the version (`sphinx_agent_runtime.__version__`);
- the smallest reproduction you can build;
- what you expected instead.

Do not open a public issue for a vulnerability before a fix is available.
Expect an acknowledgement within a few days. This is a small project; there is
no bounty programme and no formal SLA.

## What counts as a security issue here

- escaping the sandbox (path, program, resource limit, environment);
- turning external text into authority (approval, permissions, session, budget);
- reaching another session's data;
- a run that reports success for a change that did not happen;
- a credential or user datum leaking into an event log or a summary.

## How fixes are handled

1. A failing test is added first, in `tests/`, that demonstrates the issue.
2. The fix lands with that test.
3. `CHANGELOG.md` records the change, the reason and the test name.
4. `docs/security.md` is updated if the documented guarantee or limit changes.

## Limits you must not assume away

`docs/limits.md` lists what this project does **not** protect against. If a
deployment needs stronger isolation (containers, separate hosts, multi-tenant
storage), that belongs to the deployment, not to this library.
