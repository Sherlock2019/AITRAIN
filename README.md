# AItrain — OpenCenter Training Lab

The OpenCenter training programmes, extracted from the `cloudmaxnew`
`workflow_dashboard` so they run on their own without the migration dashboard
around them.

## The labs

| Band | Prefix | What it is |
|---|---|---|
| OpenCenter Boot Camp | `ocqs-` | First cluster in an isolated sandbox — install, init, credentials, GitOps repo, validate, deploy. Real lab session with a training log. |
| Advanced OpenCenter Training | `ocqp-` | Fifteen modules across five levels: plan and build, make it useful and safe, operate, expand, recover. |
| Kafka Training Lab | `ockl-` | Nine hands-on missions, 4–5 hours — Strimzi/KRaft cluster, topics, consumer groups, failure recovery, metrics, ACLs, teardown. |
| Enterprise AI & Uniphore Specialist Lab | `ocai-` | Nine missions, 5–6 hours — GPU pools, model serving, event-driven inference, RAG, PII/Kyverno guardrails, cost. Vendor specifics are `<uniphore-*>` placeholders. |
| Certification | `ocqc-` | OCCA/OCCX tracks and the graduation criteria. |
| Lab template | `ocnew-` | Copy-ready skeleton for authoring a new lab. Not a programme. |

## Running it

```bash
pip install -r requirements.txt
python3 app.py                  # http://127.0.0.1:5003
```

| Variable | Default | Meaning |
|---|---|---|
| `AITRAIN_PORT` | `5003` | Listen port |
| `AITRAIN_HOST` | `127.0.0.1` | Bind address |
| `AITRAIN_HTTPS` | `0` | Set `1` behind TLS so the session cookie is marked Secure |
| `FLASK_SECRET_KEY` | random | Set it to keep sessions across restarts |
| `OPENCENTER_TRAINING_MAX_COMMANDS` | `50` | Concurrent lab commands across all learners |
| `OPENCENTER_TRAINING_LAB_BASE` | temp dir | Where per-learner lab HOMEs are created |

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
