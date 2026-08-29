# AItrain — OpenCenter Training Lab

The OpenCenter training programmes, extracted from the `cloudmaxnew`
`workflow_dashboard` so they run on their own without the migration dashboard
around them.

## The learning path

Seven programmes in one sequence, ending in certification.

| # | Band | Prefix | What it is |
|---|---|---|---|
| 1 | OpenCenter Quick Starter | `ocqs-` | First cluster in an isolated sandbox — install, init, credentials, GitOps repo, validate, deploy. Real lab session with a training log. |
| 2 | Advanced OpenCenter Training | `ocqp-` | Fifteen modules across five levels: plan and build, make it useful and safe, operate, expand, recover. |
| 3 | Kafka Training Lab | `ockl-` | Nine hands-on missions, 4–5 hours — Strimzi/KRaft cluster, topics, consumer groups, failure recovery, metrics, ACLs, teardown. |
| 4 | OpenCenter CLI Deep Dive | `ocdd-` | Ten missions, 4–5 hours — build the CLI from source, walk all 80 commands across the seven lifecycle stages, run the test bench against your own build, read the evidence, then rediscover six real defects and file new ones. |
| 5 | OpenCenter CLI for AI Services | `ocda-` | Eight missions, 3–3.5 hours — GPU pools, the AI service stack, model credentials and policy guardrails, expressed through the CLI's ordinary verbs. |
| 6 | AI Services Training Lab | `ocai-` | Nine missions, 5–6 hours — GPU pools, model serving, event-driven inference, RAG, PII/Kyverno guardrails, cost. Vendor specifics are `<uniphore-*>` placeholders. |
| 7 | OpenCenter AI Certification Lab | `ocqc-` | OCCA/OCCP/OCCX tracks and the graduation criteria. |
| — | Lab template | `ocnew-` | Copy-ready skeleton for authoring a new lab. Not a programme. |

The path diagram in `_panel_training.html`, the index cards, the `{% include %}`
order in `#train-labs-mount` and the stage bar in `training.html` are all in this
same order. Keep them that way when adding a band.

## The two CLI bands

These two are built differently from the rest, on purpose.

**The command reference is not written by hand.** The deep dive renders itself
from `/api/opencenter/cli-catalog`, which serves the test bench's own
`config/commands.json` — the file generated from the CLI's help tree. 80
commands across 4 environments, each with its stage, task group, usage, whether
it mutates, and a ready-to-run invocation. A hand-written reference for that
many commands starts drifting from the binary the day it is written.

Point `OPENCENTER_CLI_CATALOG` at that file, or clone `fullopenclitestbench`
next to this app. When it is absent the endpoint returns `configured: false` and
the band shows a setup card — the other missions still work.

The catalogue also carries a `binary` key holding the absolute path of whoever
generated it. That is host layout disclosure, so the endpoint strips it;
`OpenCenterCliCatalogEndpoint` pins that.

**A learner's bug report is a bench Finding.** Filing uses the existing
`/api/opencenter/lab-feedback` with `kind: "cli_defect"` and the fields of
`internal/e2e.Finding` — command, environment, expected, actual, cause,
category, regression, reproduce. Reports therefore merge with the bench's
`report.json` instead of becoming a second, incompatible bug list, and they
inherit the cohort review and the redacted training-log CSV export for free.

The nine categories are a closed set, validated server-side. A release gate that
cannot tell a provider outage from a product defect will either block good
builds or ship broken ones.

### One thing to keep true

**The openCenter CLI has no AI-specific commands.** There is no `opencenter ai`,
no `gpu` verb, no model-serving subcommand. GPU pools are `cluster pool`, the AI
stack is `cluster set opencenter.services.<name>.enabled`, and model credentials
are `secrets`. `_lab_cli_ai.html` teaches it that way and mission 1 has the
learner verify it against their own binary. Inventing a friendlier-sounding
command would teach people to type something that does not exist — which is the
exact failure the band before it exists to catch.

## Running it

```bash
./start.sh              # foreground on http://127.0.0.1:5003, Ctrl-C to stop
./start.sh --daemon     # detached, with a pidfile and a log
./start.sh --restart    # stop whatever is running, start a fresh daemon
./start.sh --stop       # stop the detached instance
./start.sh --status     # is it up, and where
./start.sh --test       # run the test suite in the same venv
```

Only one instance runs at a time. If a daemon is already up, a plain
`./start.sh` says so and points at `--status`, `--restart` and `--stop` rather
than starting a second process on the same port.

If you get `Permission denied`, the executable bit was lost — that happens when
the file is edited over the `\\wsl.localhost\...` mount from Windows. Fix with
`chmod +x start.sh`.

`start.sh` creates `.venv/`, installs `requirements.txt` when it changes, and
generates a session secret on first run. Nothing it writes lands inside the
checkout — the secret, the pidfile, the log and the learner workspaces all go
to `~/.local/state/aitrain/` (mode `0700`), so none of them can be committed.

The manual path still works if you prefer it:

```bash
pip install -r requirements.txt
python3 app.py                  # http://127.0.0.1:5003
```

| Variable | Default | Meaning |
|---|---|---|
| `AITRAIN_PORT` | `5003` | Listen port |
| `AITRAIN_HOST` | `127.0.0.1` | Bind address |
| `AITRAIN_HTTPS` | `0` | Set `1` behind TLS so the session cookie is marked Secure |
| `FLASK_SECRET_KEY` | from state dir | Overrides the generated key |
| `AITRAIN_STATE_DIR` | `~/.local/state/aitrain` | Secret, pidfile, log, lab workspaces |
| `AITRAIN_VENV` | `./.venv` | Virtualenv location |
| `OPENCENTER_TRAINING_MAX_COMMANDS` | `50` | Concurrent lab commands across all learners |
| `OPENCENTER_TRAINING_LAB_BASE` | `$AITRAIN_STATE_DIR/labs` | Where per-learner lab HOMEs are created |
| `OPENCENTER_TRAINING_ALLOWED_AUTH_HOSTS` | — | Extra Keystone hosts beyond `*.rackspacecloud.com` |
| `OPENCENTER_TRUST_SSO_HEADERS` | `0` | Trust `X-Auth-Request-*` — only ever behind an IdP proxy |
| `OPENCENTER_SSO_LOGIN_URL` | — | Where the Sign in button sends the browser |

`start.sh` warns when `AITRAIN_HOST` is not loopback: binding to an interface
puts the lab command runner on the network, which is supported only behind an
identity-aware proxy with `OPENCENTER_TRUST_SSO_HEADERS=1` and TLS.

## The UI

The page shell is the cloudmaxnew dashboard's: the same `<header>` neon sign
and ticker, the same three-way `#top-theme-dropdown` (Dark / Flex Skyline /
Apollo, sharing the `osflex_global_theme_v2` key so a theme picked in either
app carries to the other), and the same `.stage-bar` — carrying the six
training bands instead of the migration journey. All of those rules already
live in `static/dashboard.css`, which is the dashboard's `_head_nav.html` style
block extracted; `templates/training.html` only renders the markup they are
written against.

The dashboard's LED departures board and its `osflex_input_cache_v1_` form
cache are deliberately not carried over: the first counts migrations this app
does not have, and the second writes every keyed input to `localStorage`,
which is the wrong place for a lab that handles cloud credentials.

## How learner isolation works

This is a *shared* training surface: several learners hit one server. Each
signed learner gets their own HOME under the lab base and their own command
process, so nobody can overwrite another learner's blueprints, GitOps
repository, credentials, logs or active cluster.

Commands typed in a lab do not run as arbitrary shell. `/api/stream/run-cmd`
checks every command against an allowlist keyed by the command's id in the
markup, rejects host-level and Docker-host operations, injects a `kubectl`
timeout, and holds a bounded semaphore so the box cannot be swamped. Mutating
endpoints additionally require the per-session `X-OpenCenter-Lab-CSRF` token.

That policy code is copied verbatim from the dashboard rather than rewritten —
it is the security boundary of the lab, and a paraphrase is a good way to put a
hole in it.

## What must never be in this repo

The labs are written around real cloud credentials, so the repo is kept free of
anything credential-shaped or environment-specific:

- **No secrets of any kind.** No OpenRC files, kubeconfigs, SSH or age keys,
  Git tokens, application-credential secrets. `.gitignore` covers the shapes
  these arrive in, and the session key is generated outside the checkout.
- **No real infrastructure.** Sample deployment records use RFC 5737
  documentation addresses (`203.0.113.0/24`) and private `10.0.10.0/24`, never
  a reachable endpoint. Credential and network IDs are `<placeholders>`.
- **No personal accounts.** GitOps repository examples use `YOUR_USER`, and
  operator names are `lab-operator`. A learner supplies their own.

Sensitive lab fields are `type="password"` and carry `data-ocqs-sensitive="1"`;
`ocqsPersist()`/`ocqpPersist()` write only non-secret context to
`sessionStorage`. Keep both properties when adding a field. Server-side,
`_opencenter_log_redact()` and `_csv_cell()` scrub the training-log exports.

### Keys the labs generate at runtime

The repo holds no key material, but a running lab does: cluster init generates
a keypair per learner. It lives under `clusters/secrets/<org>/<cluster>/ssh/`,
which `/api/opencenter/export-bundle` does not archive — the bundle covers only
`clusters/blueprints/<org>/<cluster>` and `clusters/gitops/<org>`. The Git
token (`.config/opencenter/tokens/`) and the SOPS age key are outside it too.

Because that bundle declares `credentials_included: false`, the export also
refuses anything key-shaped by name *or* by content sniff, and runs non-YAML
text (`.txt`, `.env`, `.sh`, `.json`, `.tfvars`, …) through the same redaction
as YAML rather than writing it through untouched.
`OpenCenterExportBundleCarriesNoCredentials` pins all of that.

## Layout

```
app.py                              Flask app: lab sessions, cohort, results,
                                    feedback, training log, command runner
templates/training.html             Page shell
templates/partials/
  _panel_training.html              Training hub: learning path, index cards,
                                    the shared .lab-* design system
  _oc_lab_prelude.html              Shared lab plumbing (session, CSRF, ocLab*)
  _lab_bootcamp.html                ocqs- Boot Camp
  _lab_advanced.html                ocqp- Advanced, 15 modules
  _lab_kafka.html                   ockl- Kafka
  _lab_certification.html           ocqc- Certification
  _lab_ai_uniphore.html             ocai- Enterprise AI
  _lab_template.html                ocnew- authoring skeleton (keep last)
  _oc_lab_scripts.html              Collapsible stage cards, run-cmd hook,
                                    shared OpenRC importer
  README.md                         Authoring guide for the partials
static/dashboard.css                .gov-* and .ocqs-* rules the bands use
static/ios-theme.css                iOS palette the panel reads its vars from
scripts/opencenter_lab_sandbox.sh   Sandbox wrapper for lab commands
tests/test_opencenter_training_lab.py
```

### One difference from the dashboard

There, a single live copy of each band was *moved* between the OpenCenter
sub-stage and the Training panel, because two static copies would duplicate
every `ocqs-`/`ocqp-`/`ocqc-` element id and break `getElementById` for both
placements. Here there is only the training placement, so the bands are
included statically into `#train-labs-mount` and the relocation machinery is
gone.

## Adding a lab

Copy `_lab_template.html`, replace its four `ocnew` ids with a unique prefix,
add an `{% include %}` in `_panel_training.html` inside `#train-labs-mount`, and
add an index card to the `.trn-grid`. Do not add a `<style>` block — the
`.lab-*` system is defined once in `_panel_training.html`. Keep the template
rendered last. See `templates/partials/README.md`.

## Tests

```bash
python3 -m pytest tests/ -q
```
