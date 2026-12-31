![browl](../icon/browl-wordmark-small.svg)

# Manual

*For browl 0.1.0.*

browl hosts one OWL ontology as a browsable website: every declared entity gets a page at a URL implied by its IRI.
This manual has a part for each of the three kinds of people who deal with a browl site. Setting up a new site? Start
with [Operating browl](operator.md).

## Contents

| Part | For | Covers |
| --- | --- | --- |
| [Operating browl](operator.md) | **Operators**, who deploy and configure the service | Requirements, deploying with Docker Compose, settings, HTTPS, upgrades, backups, troubleshooting |
| [Deploying on Kubernetes](kubernetes.md) | **Operators** using Kubernetes or another container orchestrator | What a platform must provide, images, example manifests, checking the sandbox's isolation |
| [Administering browl](admin.md) | **Admins**, who sign in to manage the ontology | Signing in, uploading an ontology, reasoning, following a load, imports, managing admins |
| [Using browl](user.md) | **Users**, who browse the ontology | The home page, downloading the ontology, entity pages, hierarchy trees, search, URLs, the JSON API, AI assistants |

Users need no account. Admins sign in with a Google account that an operator or another admin has listed. One person
can of course be all three.

## Related documents

- [`AUTHENTICATION.md`](../AUTHENTICATION.md): registering browl's Google sign-in, step by step. Operators need it.
- [`DESIGN.md`](../DESIGN.md): requirements, technical decisions and the plan. The manual describes what browl does;
  the design doc says why, and what's still to come.
- [`CONTRIBUTING.md`](../../CONTRIBUTING.md): setting up to develop browl.

## About the screenshots

The screenshots show a small demo ontology, [`pets.ttl`](../../browl/deploy/pets.ttl), loaded with ELK, as `browl demo`
loads it. [`scripts/manual_screenshots.py`](../../scripts/manual_screenshots.py) retakes them; retake them when the
pages they show change.
