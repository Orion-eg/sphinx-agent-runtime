# Project identity: the decision, and the options weighed

**Decided by the maintainers on 2026-12-07.**

| Field | Value |
| --- | --- |
| Product name | **SPHINX** |
| Tagline | **Think. Act. Verify.** |
| Attribution | **by ORION** (an independent product of the ORION family) |
| Package | `pip install sphinx-agent-runtime`, `import sphinx_agent_runtime` |

The rename touched names, docs and metadata only: no logic, no interface and no
architecture changed, and `ORION` core was not touched. Nothing is published.

The three options below are kept as the record of what was weighed before the
decision.

A name is not just a label here: it decides whether the project reads as a
component of a private system or as a standalone library, and it decides how much
trademark work is needed before a public release.

## Option A: keep "ORION Agent Runtime"

`pip install orion-agent-runtime`, `import orion_agent_runtime`.

**Pros**
- Nothing changes: package name, imports, docs, the Drive folder, the report.
- Continuity for anyone who already followed the extraction.
- Signals where the ideas came from, which is honest and useful context.

**Cons**
- It reads as part of ORION, which stays private. External developers may assume
  they need the private system, or that the public project is a subset of it.
- The mark belongs to the parent project. Publishing under it needs a trademark
  check and, if the maintainers ever licenses ORION, a clear separation of the two.
- It makes the library harder to adopt on its own merits; the name carries
  baggage that the code does not.
- Search results will mix the two projects permanently.

## Option B: an independent name in the ORION family

Same constellation, different word. Candidates: **Orionis**, **Alnitak**, **Saiph**.
Example: `pip install orionis-runtime`, `import orionis_runtime`.

**Pros**
- Keeps the lineage visible without claiming the parent mark.
- Distinct search results and a distinct PyPI page.
- Short, pronounceable, and reads as a library rather than a product.

**Cons**
- Still points at the constellation, so the association stays (which may be
  exactly what is wanted, or exactly what is not).
- Star names are used by other software and by astronomy projects; each candidate
  needs a trademark and PyPI check before adoption (for example, "Alnitak" and
  "Saiph" are used in astronomy tooling).
- A rename touches the package name, the import path, every code sample, the
  docs, the Dockerfile and the release scripts. About an hour of mechanical work,
  plus a migration note for anyone who installed the old name.

## Option C: a fully independent name

Nothing astronomical. Candidates: **Attest**, **Keel**, **Warrant**. Example:
`pip install attest-runtime`, `import attest_runtime`.

**Pros**
- No inherited meaning and no ambiguity with the private system.
- Positions the project on what it actually does: verified execution.
- Cleanest path for trademark and for a first public release.

**Cons**
- Loses the family connection entirely; the extraction story becomes a footnote
  rather than part of the identity.
- Common English words are usually already taken on PyPI and by other projects
  (there is an "Anvil" web framework and an "Attest" testing library, for
  example), so the final choice needs a real availability check.
- Same mechanical rename cost as Option B.

## Recommendation

Option B, with a name checked for availability, if the maintainers wants the lineage
visible. Option C if the goal is a standalone library that stands on its own.
Option A only if the maintainers intends the public project to remain explicitly tied
to ORION.

**None of this is applied.** Whatever is chosen, the change is: package name in
`pyproject.toml`, the `src/` directory name, the import path, the docs, the
examples, the Dockerfile, the release scripts, and a `MIGRATION.md` note. The code
itself does not change.

## Availability checks (2026-12-07, public searches only)

Nothing was registered, reserved or requested. These are the results of public
lookups at the time of the rename.

**PyPI**

| Name | Result |
| --- | --- |
| `sphinx` | **taken**: the Sphinx documentation generator (v9.2.0, maintained by Adam Turner and Georg Brandl) |
| `sphinx-agent-runtime` | not found (`/pypi/<name>/json`, `/project/`, `/simple/` all 404) |
| `sphinx_agent_runtime` | not found |
| `sphinx-runtime` | not found |

This is why the package is `sphinx-agent-runtime` and the import is
`sphinx_agent_runtime`, not `sphinx`: importing a module named `sphinx` would
shadow the documentation tool in any environment that uses both.

**GitHub**: a repository search for `sphinx-agent-runtime` returned 0 results.

**Trademark (public databases only, not legal advice)**: "SPHINX" is a registered
US trademark owned by Sphinx Labs, Inc. (San Francisco): registration #8009162,
class 42, "Computer & Software Services & Scientific Services", for software that
integrates AI agents into compliance workflows, with a second application
(serial 99014968) at statement-of-use. That company sells an AI-agent product for
financial compliance under the same word mark.

What that means in practice: nothing is blocked for private, unpublished use. A
public launch under the name SPHINX in the AI-agent software space is the case a
lawyer needs to look at, and that decision belongs to the maintainers.
