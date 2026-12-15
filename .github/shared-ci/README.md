# Shared CI of the custom apps

The custom apps of the bench share one CI, kept here in `.github/workflows/`. Each app keeps its own short
`ci.yml`, `linter.yml` and `live.yml`, which call the reusable workflows here with that app's inputs. The
copies of these files had drifted apart before this.

The shared CI is here because a public repository can call only reusable workflows that are themselves in a
public repository. The apps are public; prestige_garden, which holds what is custom to the bench, is private.
woocommerce_conduit is the largest app.

| File (`.github/workflows/`) | What it does |
|---|---|
| `versions.yml` | The one place for the Frappe, ERPNext, Python, Node and MariaDB versions. Its output `json` goes to every other workflow. |
| `app-tests.yml` | An app's server tests: a bench, ERPNext, the apps it needs, the checkout, one site, and `run-tests` for each app in `test-apps`. On a push to the app's default branch, once the tests pass, it starts prestige_garden's Integration (see the INTEGRATION_TOKEN steps below). |
| `app-lint.yml` | pre-commit, Frappe's Semgrep rules (pull requests only) and pip-audit. |
| `app-live.yml` | Live tests (`development/CLAUDE.md`, "Live tests"). It has the `changes` job and runs in the caller's Environment `live`, with the secrets the caller names. With `command`, it runs a script of the app's own in place of the bench on the runner (this app's `live_tests/run.sh`). |
| `ci.yml`, `linter.yml`, `live.yml` | This app's own callers. They use `./` paths, so a pull request here tests its own changes to the shared workflows on this app. |

`callers/<app>/` holds the other apps' new workflows. They call
`MrPondi/woocommerce_conduit/.github/workflows/<file>@version-16`.

prestige_garden keeps **Integration** (`.github/workflows/integration.yml` there), because it reads that
repository's `docker/apps.json`, the image's apps. It installs every app on one site in that file's order and
runs every app's tests there. It calls `versions.yml` and `app-tests.yml` here. It runs on prestige_garden's
pull requests, weekly, by hand, and when an app's push sends `repository_dispatch` `app-pushed`.

## Versions

`versions.yml` pins Frappe `v16.65.0` and ERPNext `v16.63.0`, the versions the development bench (production
for now) runs. It also pins Python 3.14, Node 24 and MariaDB 11.8. Each app's CI and live tests test against
those tags: the **pinned** track. A failure there is the app's fault, not upstream's, and a re-run sees the same code.

Integration also runs the **branch** track, the tip of `version-16`. That is what prestige_garden's `image.yml`
builds and what a `bench update` would bring. It runs weekly (Monday 01:00 UTC, two hours before the image's
weekly rebuild) and when started by hand. If it fails on the branch track but passes on the pinned one,
upstream changed something an app depends on. You see it before a bench update or the image ships it.

To bump, edit `versions.yml` in a pull request here, when production moves.
- This app's CI tests the new versions in that pull request.
- Once the pull request merges to `version-16`, every app's next run uses them. This app's push also starts
  Integration, given the INTEGRATION_TOKEN secret, so all the apps are tested together right away.

## Every app depends on `version-16` here

The other apps call these workflows at `version-16`, so a broken commit to them here breaks every app's CI.
Changes to `.github/workflows/` here go through a pull request, where this app's CI tests them on this app. If
that ever isn't enough, tag a release here (e.g. `ci-v1`) and point the callers at the tag.

## Dropping the callers into an app

For polish_payments, polish_shipping, ksef_bridge and posnet_connector:

1. Copy `callers/<app>/*.yml` over the app's `.github/workflows/`. The names match the old files.
2. polish_shipping: delete `.github/helper/install.sh`, which nothing calls any more.
3. Optional: add the secret INTEGRATION_TOKEN (below), so the app's pushes start Integration.

prestige_garden's own `ci.yml` and `linter.yml` already call these workflows.

The callers work only once these workflows are on `version-16` here.

## Settings

- **Who can call the workflows.** This repository is public. Its workflows can be called by the other public
  apps and by the private prestige_garden: prestige_garden's Actions settings allow all actions and reusable
  workflows, which is the default.
- **Live tests' secrets** stay where they are: in each app's Environment `live`. The callers pass
  `secrets: inherit`, the only way an environment's secrets reach a reusable workflow. They also grant
  `actions: read`, for the `changes` job. This app has no Environment `live` yet; the first run of
  `live.yml` creates an empty one, and its live tests need no secret.
- **INTEGRATION_TOKEN** (optional, per app, this one included). Create a fine-grained token with access to
  `prestige_garden` only and Contents: Read and write (`repository_dispatch` needs that). Add it as the
  repository secret INTEGRATION_TOKEN in each app. Without it, the "Start Integration" job does nothing, and
  Integration still runs weekly and on prestige_garden's pull requests.
