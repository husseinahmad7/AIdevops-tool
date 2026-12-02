# AIdevops

<!-- impeccable:product-schema 1 -->

## Platform

web

The website introduces the Python CLI and Linux host runner; it is not a hosted
deployment dashboard.

## Users

Developers deploying local Compose applications to their own servers, and AI
agents acting through restricted MCP tools. This audience comes from the owner's
original product brief.

## Product Purpose

Make repeatable application deployment possible without requiring GitHub or
GitLab as a deployment authority. Build sealed artifacts locally, authorize
operations on the host, and inspect durable outcomes and fresh observations.

## Capabilities and Constraints

Implemented: Podman preparation, restricted SSH transport, Docker host execution,
blue/green HTTP rollouts, worker fencing, bounded logs, PostgreSQL recovery,
HTTP contracts, CLI and MCP. Python 3.11+, a systemd Linux Docker 28+ host, Docker
Compose v2 and host enrollment are required. The legacy services are a separate
demonstration. Native PHP/MariaDB support is not implemented.

## Evidence on Hand

`docs/runner/VALIDATION.md` distinguishes current local contracts from historical
native-runtime evidence. Preserve that distinction in public copy. No customer
testimonials, adoption counts, commercial plans, or new production guarantees
have been supplied. Public repository visibility does not establish a software
license; do not invent a licensing claim.

## Product Principles

- Host-owned policy is authoritative.
- Approval and apply are separate capabilities.
- Queued, failed and uncertain operations remain distinct.
- Secret values stay outside sealed artifacts.
- Current health and historical operation outcomes are separate evidence.

## Website Implementation

Implementation choice for the authorized introduction page: buildless HTML, CSS
and JavaScript in `site/`, published with GitHub Pages. The primary actions are
reading the deployment guide and exploring the public source. An interactive
walkthrough must be labelled illustrative and must perform no remote operations.
