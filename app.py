#!/usr/bin/env python3
"""AI Training Lab — standalone Flask app.

Extracted from the cloudmaxnew workflow_dashboard so the OpenCenter training
programmes can run on their own, without the migration dashboard around them.

Everything below the header is lifted verbatim from that dashboard's app.py.
The lab sandbox, the command allowlist and the per-learner HOME isolation are
the security boundary of a *shared* training surface, so they are copied rather
than reimplemented.

Layout
    /                       the Training & Tutorials hub (all labs)
    /api/opencenter/...     lab session, cohort, results, feedback, log
    /api/stream/run-cmd     the allowlisted command runner (SSE)
"""
import csv
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
)
import yaml as _yaml

BASE_DIR = Path(__file__).resolve().parent

app = Flask(__name__, template_folder="templates", static_folder="static")
if not app.secret_key:
    app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("AITRAIN_HTTPS", "0").strip().lower()
    in {"1", "true", "yes"},
)

# The dashboard busts template caches with the app's mtime; keep the same knob
# so the copied templates that reference it keep working.
_CACHE_BUST = str(int(Path(__file__).stat().st_mtime))


@app.get("/")
def training_home():
    return render_template("training.html", cache_bust=_CACHE_BUST)


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "aitrain"})


# ── Training lab core: isolation, sandbox policy, command allowlist ──────────
# OpenCenter Quick Start is a shared training surface. Each signed learner gets
# an isolated HOME and command process so learners cannot overwrite another
# learner's blueprints, GitOps repository, credentials, logs, or active cluster.
_OPENCENTER_SERVER_HOME = Path.home().resolve()
_OPENCENTER_LAB_BASE = Path(
    os.environ.get(
        "OPENCENTER_TRAINING_LAB_ROOT",
        str(Path(tempfile.gettempdir()) / "opencenter-training-labs"),
    )
).resolve()
_OPENCENTER_LAB_BASE.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(_OPENCENTER_LAB_BASE, 0o700)
except OSError:
    pass
_OPENCENTER_LAB_SANDBOX = (
    Path(__file__).resolve().parent / "scripts" / "opencenter_lab_sandbox.sh"
)
_OPENCENTER_LAB_PROTECTED_PATHS = {
    "/api/opencenter/cohort-review",
    "/api/opencenter/lab-result",
    "/api/opencenter/lab-feedback",
    "/api/opencenter/lab-feedback-answer",
    "/api/opencenter/training-log",
    "/api/opencenter/training-log.csv",
    "/api/opencenter/deploy-readiness",
    "/api/opencenter/clusters",
    "/api/opencenter/export-bundle",
    "/api/opencenter/restore-bundle",
    "/api/openstack/quota-check",
    "/api/openstack/force-delete-security-group",
    "/api/openstack/free-fips",
    "/api/openstack/ensure-appcred",
    "/api/openstack/networks",
    "/api/openrc/patch-config",
    "/api/openrc/read-config",
    "/api/openrc/save-config",
    "/api/openrc/edit-config",
    "/api/stream/run-cmd",
}
_OPENCENTER_LAB_COMMAND_LOCK = threading.Lock()
_OPENCENTER_LAB_RUNNING: Dict[str, subprocess.Popen] = {}
_OPENCENTER_COHORT_LOCK = threading.Lock()
# Concurrent *commands* across the whole lab, not concurrent learners - sessions
# themselves are uncapped. Each slot is a subprocess plus a long-lived SSE stream
# held for the duration (up to OPENCENTER_TRAINING_DEPLOY_TIMEOUT_SECONDS, 90min
# by default), and the server is werkzeug threaded=True in a single process, so
# every slot in flight is also a thread parked on that stream. Raise with care
# and watch RAM and thread count; lower it if the dashboard turns sluggish.
_OPENCENTER_LAB_CAPACITY = threading.BoundedSemaphore(
    max(1, int(os.environ.get("OPENCENTER_TRAINING_MAX_COMMANDS", "50")))
)


def _opencenter_lab_identity(create_local: bool = False) -> Optional[Dict[str, Any]]:
    """Resolve the authenticated learner without using their name in a path."""
    subject = str(request.environ.get("REMOTE_USER") or "").strip()
    display = subject
    source = "remote-user" if subject else ""

    if not subject:
        for key in ("sso_user", "sso_email", "user_email", "authenticated_user"):
            value = session.get(key)
            if isinstance(value, dict):
                candidate = value.get("email") or value.get("username") or value.get("id")
            else:
                candidate = value
            candidate = str(candidate or "").strip()
            if candidate:
                subject = candidate
                display = candidate
                source = "signed-session"
                break

    trust_headers = os.environ.get("OPENCENTER_TRUST_SSO_HEADERS", "0").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not subject and trust_headers:
        header_names = [
            item.strip()
            for item in os.environ.get(
                "OPENCENTER_SSO_HEADERS",
                "X-Auth-Request-Email,X-Forwarded-User,X-SSO-User",
            ).split(",")
            if item.strip()
        ]
        for header_name in header_names:
            candidate = str(request.headers.get(header_name) or "").strip()
            if candidate:
                subject = candidate
                display = str(
                    request.headers.get("X-Auth-Request-Preferred-Username")
                    or request.headers.get("X-Forwarded-Preferred-Username")
                    or candidate
                ).strip()
                source = header_name
                break

    if not subject:
        manual_name = re.sub(
            r"[\x00-\x1f\x7f]",
            "",
            str(session.get("opencenter_manual_name") or ""),
        ).strip()[:80]
        manual_id = str(session.get("opencenter_manual_id") or "")
        if manual_name and re.fullmatch(r"[a-f0-9]{24}", manual_id):
            subject = f"manual:{manual_id}"
            display = manual_name
            source = "manual-training-login"

    authenticated = bool(subject) and source != "manual-training-login"
    if not subject:
        allow_anonymous = os.environ.get(
            "OPENCENTER_ALLOW_ANONYMOUS_LAB", "0"
        ).strip().lower() in {"1", "true", "yes"}
        if not allow_anonymous:
            return None
        local_id = str(session.get("opencenter_local_learner") or "")
        if create_local and not re.fullmatch(r"[a-f0-9]{24}", local_id):
            local_id = secrets.token_hex(12)
            session["opencenter_local_learner"] = local_id
        if not re.fullmatch(r"[a-f0-9]{24}", local_id):
            return None
        subject = f"local:{local_id}"
        display = f"Local learner {local_id[:6]}"
        source = "local-training-session"

    subject = re.sub(r"[\x00-\x1f\x7f]", "", subject)[:512]
    display = re.sub(r"[\x00-\x1f\x7f]", "", display)[:160] or "Signed-in learner"
    identity_id = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:24]
    role_claim = ""
    for key in ("sso_role", "user_role"):
        candidate = session.get(key)
        if candidate:
            role_claim = str(candidate)
            break
    if source == "manual-training-login":
        role_claim = str(session.get("opencenter_manual_role") or "Student")
    cohort = str(session.get("training_cohort") or "").strip()
    if trust_headers:
        role_claim = str(
            request.headers.get("X-SSO-Role")
            or request.headers.get("X-Auth-Request-Groups")
            or request.headers.get("X-Forwarded-Groups")
            or role_claim
        )
        cohort = str(
            request.headers.get("X-Training-Cohort")
            or request.headers.get("X-SSO-Cohort")
            or cohort
        ).strip()
    configured_instructors = {
        item.strip().casefold()
        for item in os.environ.get("OPENCENTER_TRAINING_INSTRUCTORS", "").split(",")
        if item.strip()
    }
    instructor_claim = bool(
        re.search(r"(?:^|[,;:\s])(instructor|trainer|teacher)(?:$|[,;:\s])", role_claim, re.I)
    )
    role = (
        "Instructor"
        if instructor_claim or subject.casefold() in configured_instructors
        else "Student"
    )
    cohort = re.sub(r"[^A-Za-z0-9_. -]", "", cohort)[:80].strip()
    if not cohort:
        cohort = os.environ.get("OPENCENTER_TRAINING_DEFAULT_COHORT", "OpenCenter Quick Start")
    cohort_id = hashlib.sha256(cohort.encode("utf-8")).hexdigest()[:20]
    return {
        "id": identity_id,
        "display": display,
        "authenticated": authenticated,
        "source": source,
        "role": role,
        "cohort": cohort,
        "cohort_id": cohort_id,
    }


def _opencenter_lab_context(create: bool = False) -> Optional[Dict[str, Any]]:
    identity = _opencenter_lab_identity(create_local=create)
    if not identity:
        return None
    lab_id = str(session.get("opencenter_lab_id") or "")
    csrf = str(session.get("opencenter_lab_csrf") or "")
    bound_identity = str(session.get("opencenter_lab_identity") or "")
    if create and (
        not re.fullmatch(r"[a-f0-9]{32}", lab_id)
        or bound_identity != identity["id"]
    ):
        lab_id = secrets.token_hex(16)
        csrf = secrets.token_urlsafe(32)
        session["opencenter_lab_id"] = lab_id
        session["opencenter_lab_csrf"] = csrf
        session["opencenter_lab_identity"] = identity["id"]
        bound_identity = identity["id"]
        session.permanent = False
    if (
        not re.fullmatch(r"[a-f0-9]{32}", lab_id)
        or not csrf
        or bound_identity not in ("", identity["id"])
    ):
        return None
    lab_root = (_OPENCENTER_LAB_BASE / identity["id"] / lab_id).resolve()
    try:
        lab_root.relative_to(_OPENCENTER_LAB_BASE)
    except ValueError:
        return None
    home = lab_root / "home"
    rootfs = lab_root / "rootfs"
    for path in (lab_root, home, rootfs):
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    try:
        (lab_root / ".last_access").touch()
    except OSError:
        pass
    return {
        "id": lab_id,
        "short_id": lab_id[:8],
        "csrf": csrf,
        "root": lab_root,
        "home": home,
        "rootfs": rootfs,
        "identity": identity,
    }


def _opencenter_lab_home() -> Path:
    context = _opencenter_lab_context(create=False)
    if not context:
        raise RuntimeError("OpenCenter training lab session is not initialized")
    return context["home"]


def _opencenter_lab_env(home: Path) -> Dict[str, str]:
    server_local_bin = _OPENCENTER_SERVER_HOME / ".local" / "bin"
    project_scripts = BASE_DIR / "scripts"
    # Stage 1 builds the CLI to ./openCenter-cli/bin/opencenter inside the
    # learner's own HOME and never installs it onto PATH (the .mise.toml build
    # task only does `go build -o bin/opencenter`). Bare `opencenter ...` in
    # every later stage therefore only worked on hosts that happened to have a
    # pre-installed copy at ~/.local/bin/opencenter - true on the dev box,
    # false on a fresh hosted deployment, where every stage failed with
    # "opencenter: command not found" for every learner.
    #
    # Putting the learner's own build directory on PATH makes the documented
    # Stage 1 flow self-sufficient: build it, and it resolves. The shared
    # server copy stays on PATH after it, so a host that does provide one
    # still works as a fallback.
    learner_cli_bin = home / "openCenter-cli" / "bin"
    return {
        "HOME": str(home),
        "USER": "opencenter-learner",
        "LOGNAME": "opencenter-learner",
        "SHELL": "/bin/bash",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", ""),
        "PATH": os.pathsep.join(
            (
                str(home / ".local" / "bin"),
                str(learner_cli_bin),
                str(server_local_bin),
                str(project_scripts),
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            )
        ),
    }


def _opencenter_lab_resolve_path(raw_path: str) -> Path:
    """Resolve a UI path into this learner's OpenCenter workspace only."""
    home = _opencenter_lab_home().resolve()
    raw = str(raw_path or "").strip()
    if not raw:
        raise ValueError("path is required")
    raw = raw.replace("${HOME}", str(home)).replace("$HOME", str(home))
    if raw == "~":
        raw = str(home)
    elif raw.startswith("~/"):
        raw = str(home / raw[2:])
    candidate = Path(raw)
    if candidate.is_absolute():
        # Accept old dashboard paths, but remap them into the learner HOME.
        try:
            relative = candidate.resolve(strict=False).relative_to(_OPENCENTER_SERVER_HOME)
            candidate = home / relative
        except ValueError:
            pass
    else:
        candidate = home / candidate
    resolved = candidate.resolve(strict=False)
    allowed = (home / ".config" / "opencenter").resolve()
    try:
        resolved.relative_to(allowed)
    except ValueError as exc:
        raise ValueError("path must stay inside this lab's OpenCenter configuration") from exc
    return resolved


def _opencenter_lab_credential_exists(raw_path: str) -> bool:
    """Does a $HOME/${HOME}/~ -templated UI path point at a real file?

    os.path.expanduser only handles a leading "~" - it leaves the literal
    string "$HOME" untouched, so a path exactly as the UI displays it (e.g.
    "$HOME/.config/opencenter/clusters/secrets/<org>/<cluster>/ssh/<cluster>")
    never matches a real file even when cluster init already generated it.
    Route through the same resolver already used for cfg_path.
    """
    if not raw_path:
        return False
    try:
        return _opencenter_lab_resolve_path(raw_path).is_file()
    except ValueError:
        return False


def _opencenter_lab_validate_remote_url(value: str, label: str = "endpoint") -> str:
    """Allow Rackspace Keystone/service endpoints or explicit training hosts."""
    raw = str(value or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"{label} must be an HTTPS URL without embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} has an invalid port") from exc
    if port not in (None, 443):
        raise ValueError(f"{label} must use HTTPS port 443")
    hostname = parsed.hostname.lower().rstrip(".")
    configured = {
        item.strip().lower().rstrip(".")
        for item in os.environ.get("OPENCENTER_TRAINING_ALLOWED_AUTH_HOSTS", "").split(",")
        if item.strip()
    }
    rackspace = hostname.endswith(".rackspacecloud.com")
    configured_match = any(
        hostname == allowed or hostname.endswith("." + allowed) for allowed in configured
    )
    if not rackspace and not configured_match:
        raise ValueError(
            f"{label} host is not approved for this lab; configure "
            "OPENCENTER_TRAINING_ALLOWED_AUTH_HOSTS for another training cloud"
        )
    return raw


# Matches only the exact token "./..." — Go's own recursive package pattern.
# The lookbehind excludes a preceding "." or "/" so "../..." never matches and
# stays subject to the traversal rule.
_GO_PACKAGE_WILDCARD_RE = re.compile(r"(?<![\w.$/-])\./\.\.\.(?![\w.])")


def _opencenter_lab_command_policy(command_id: str, command: str) -> Tuple[bool, str]:
    """Bound the legacy tutorial command runner to documented lab operations."""
    command_id = str(command_id or "").strip()
    command = str(command or "").strip()
    if not re.fullmatch(
        r"(?:ocqs|ocqp|ocdd|ocda|ocpl|clf)-(?:cmd-[A-Za-z0-9_-]+|lab-[A-Za-z0-9_-]+)",
        command_id,
    ):
        return False, "unknown OpenCenter lab operation"
    if not command or len(command) > 30000 or "\x00" in command or "\r" in command:
        return False, "invalid or oversized lab command"
    lowered = command.lower()
    # Go's recursive package pattern "./..." is a downward glob - it selects
    # packages beneath the current directory and cannot reach a parent - but it
    # contains ".." and so would trip the traversal check below. The CLI deep
    # dive builds and tests Go from source, so strip that one exact token
    # first. The lookbehind keeps "../..." out: anything with a real parent
    # segment is left intact for the check to reject.
    traversal_probe = _GO_PACKAGE_WILDCARD_RE.sub(" ", command)
    if ".." in traversal_probe:
        # The lab isolates learners by directory under _OPENCENTER_LAB_BASE, not
        # by OS user or chroot, so ".." is genuinely dangerous here - it is how
        # one learner could reach a sibling session's kubeconfig or credentials
        # (e.g. "cd ../../<other-session-id>"). But a single, standalone "cd .."
        # is a common, safe idiom (build in a subdirectory, then return to the
        # parent - still fully inside the same sandbox) and documented curriculum
        # steps use exactly that. Allow only that one exact shape: the command
        # must contain ".." exactly once, and that occurrence must be a bare
        # "cd .." clause with nothing else on it. Anything else containing ".."
        # - chained "cd ..;cd ..", "cd ../foo", a ".." inside another path -
        # still hits this check as before.
        if traversal_probe.count("..") != 1 or not re.search(
            r"(?:^|[;&\n]|&&|\|\|)\s*cd\s+\.\.\s*(?=$|[;&\n]|&&|\|\|)", traversal_probe
        ):
            return False, "parent-directory traversal is not allowed in lab commands"
    if str(_OPENCENTER_LAB_BASE).lower() in lowered:
        return False, "lab internals cannot be addressed by commands"
    blocked_paths = re.search(
        r"(?<![A-Za-z0-9_.-])/(?:boot|etc|proc|root|sys|var|home|usr|opt|mnt|tmp)(?:/|\b)",
        command,
    )
    if blocked_paths and not command.startswith(str(_OPENCENTER_SERVER_HOME)):
        return False, "host filesystem paths are not available inside the lab"
    if re.search(r"(?<![:A-Za-z0-9_$~.-])/(?:\s|$)", command):
        return False, "the host filesystem root is not available inside the lab"
    blocked_tools = re.search(
        r"(?:^|[;&|()\n]\s*|\b(?:command|env|xargs)\s+)"
        r"(?:sudo|su|mount|umount|chroot|unshare|nsenter|systemctl|service|"
        r"kill|pkill|killall|reboot|shutdown|poweroff|mkfs|fdisk|parted|dd|"
        r"bash|dash|zsh|fish|sh|python\d*|perl|ruby|node|php|socat|nc|netcat)\b",
        lowered,
    )
    if blocked_tools:
        return False, "that host-level operation is not available in a shared training lab"
    if re.search(r"\bdocker\s+(?:run|exec|cp|volume|system|context)\b", lowered):
        return False, "direct Docker host access is disabled in the shared training lab"
    if "curl " in lowered and not (
        command_id.endswith(("pre-mise", "check-services"))
        or command_id.startswith(("ocqs-lab-url", "ocqp-lab-url"))
    ):
        return False, "network downloads are limited to the documented prerequisite step"
    required_markers = (
        "opencenter",
        "kubectl",
        "git",
        "flux",
        "openstack",
        "opentofu",
        "mise",
        "ssh-keygen",
        "gh ",
        "grep",
        "curl",
        "ls ",
        "tail ",
        "mkdir ",
        "cp ",
        "printf ",
        "echo ",
        "test ",
        # CLI deep dive (ocdd-): the learner builds openCenter-cli from source in
        # their own lab HOME and drives the test bench against it. Spelled out
        # per subcommand rather than as a bare "go " - that would match any
        # command containing the word, which is not an allowlist.
        "go build",
        "go test",
        "go vet",
        "gofmt",
        "bench ",
    )
    if not any(marker in lowered for marker in required_markers):
        return False, "command is outside the OpenCenter training curriculum"
    return True, ""


_KUBECTL_GET_RE = re.compile(r"\bkubectl\s+get\b")


def _opencenter_inject_kubectl_timeout(command: str) -> str:
    """kubectl has no default request timeout, so 'kubectl get' against an
    unreachable API server - e.g. a cluster that was only initialised, never
    deployed - retries with client-go's internal backoff for as long as the
    caller lets it run (in practice several minutes), filling the lab
    terminal with repeated connection-refused noise instead of failing fast.

    Inserted right after "get" - a global kubectl flag valid anywhere in the
    arg list - rather than at the end of the shell clause, so it is not
    swallowed by a trailing pipe such as "| head -30".
    """
    out = []
    pos = 0
    for match in _KUBECTL_GET_RE.finditer(command):
        out.append(command[pos:match.end()])
        tail = command[match.end():match.end() + 40]
        if "--request-timeout" not in tail:
            out.append(" --request-timeout=15s")
        pos = match.end()
    out.append(command[pos:])
    return "".join(out)


def _count_opencenter_clusters():
    """Cluster blueprints on this deployer host.

    Same definition and same directory shape as /api/monitoring/clusters: a
    cluster counts once it has a rendered `<name>-config.yaml`, which is what
    `opencenter cluster configure` produces. Counting blueprints rather than
    live clusters is deliberate — the board reports what is in transit to the
    OpenCenter gate, and reaching a blueprint is the point at which a workload
    is committed to that path.
    """
    root = Path.home() / ".config" / "opencenter" / "clusters" / "blueprints"
    if not root.is_dir():
        return 0
    seen = 0
    try:
        for org_dir in root.iterdir():
            if not org_dir.is_dir():
                continue
            for cluster_dir in org_dir.iterdir():
                if not cluster_dir.is_dir():
                    continue
                if (cluster_dir / ("%s-config.yaml" % cluster_dir.name)).is_file():
                    seen += 1
    except OSError:
        return 0
    return seen


# ── Session / SSO identity ──────────────────────────────────────────────────
def _sso_login_url():
    """Where the Sign in button sends the browser.

    Deliberately configuration-driven rather than an embedded OIDC client: in
    every supported deployment the Microsoft Entra handshake happens *in front*
    of this app (oauth2-proxy / an IdP-aware ingress), which then presents the
    identity through the headers _opencenter_lab_identity() already trusts. That
    keeps the password, the MFA prompt and the tokens entirely out of this
    process - it never sees a credential and has nothing to leak.
    """
    return str(os.environ.get("OPENCENTER_SSO_LOGIN_URL", "") or "").strip()


def _sso_logout_url():
    return str(os.environ.get("OPENCENTER_SSO_LOGOUT_URL", "") or "").strip()


@app.get("/api/auth/whoami")
def auth_whoami():
    """Read-only identity for the header button.

    Unlike /api/opencenter/lab-session this never provisions a lab workspace, so
    it is safe to call on every page load.
    """
    identity = _opencenter_lab_identity(create_local=False)
    login_url = _sso_login_url()
    if not identity:
        return jsonify(
            {
                "ok": True,
                "signed_in": False,
                "sso_configured": bool(login_url),
                "login_url": login_url,
            }
        )
    return jsonify(
        {
            "ok": True,
            "signed_in": True,
            "authenticated": identity["authenticated"],
            "display": identity["display"],
            "role": identity["role"],
            "cohort": identity["cohort"],
            "source": identity["source"],
            "sso_configured": bool(login_url),
            "login_url": login_url,
            "logout_url": _sso_logout_url(),
        }
    )


@app.get("/api/auth/login")
def auth_login():
    """Hand off to the configured identity provider.

    Returns 501 rather than improvising a login form when nothing is configured:
    a password box that is not wired to Entra would train people to type their
    company credentials into an unauthenticated page, which is precisely the
    habit an SSO rollout exists to prevent.
    """
    target = _sso_login_url()
    if not target:
        return jsonify(
            {
                "ok": False,
                "error": "Single sign-on is not configured on this deployment.",
                "hint": "Set OPENCENTER_SSO_LOGIN_URL and OPENCENTER_TRUST_SSO_HEADERS=1 "
                        "once the identity-aware proxy is in front of this app.",
            }
        ), 501
    return redirect(target)


@app.post("/api/auth/logout")
def auth_logout():
    """Clear the local session. The IdP session is ended by the proxy's own
    sign-out URL, which the caller follows next if one is configured."""
    for key in (
        "sso_user", "sso_email", "user_email", "authenticated_user",
        "sso_role", "user_role", "training_cohort",
        "opencenter_manual_name", "opencenter_manual_id", "opencenter_manual_role",
    ):
        session.pop(key, None)
    return jsonify({"ok": True, "logout_url": _sso_logout_url()})


# ── Lab session, cohort, results, feedback, training log ────────────────────
@app.get("/api/opencenter/lab-session")
def opencenter_lab_session():
    context = _opencenter_lab_context(create=True)
    if context is None:
        return jsonify(
            {
                "ok": False,
                "error": "Sign in with SSO or create a Student/Instructor session to start the lab",
                "sso_required": True,
            }
        ), 401
    return jsonify(
        {
            "ok": True,
            "lab_id": context["short_id"],
            "csrf": context["csrf"],
            "suggested_org": f"lab-{context['short_id']}",
            "suggested_cluster": f"first-cluster-{context['short_id']}",
            "workspace": "$HOME/.config/opencenter",
            "mode": "shared-training-sandbox",
            "learner": context["identity"]["display"],
            "sso_authenticated": context["identity"]["authenticated"],
            "identity_source": context["identity"]["source"],
            "role": context["identity"]["role"],
            "cohort": context["identity"]["cohort"],
        }
    )


@app.post("/api/opencenter/training-login")
def opencenter_training_login():
    body = request.get_json(force=True, silent=True) or {}
    name = re.sub(
        r"[\x00-\x1f\x7f]",
        "",
        str(body.get("name") or ""),
    ).strip()[:80]
    role = str(body.get("role") or "").strip().title()
    if len(name) < 2:
        return jsonify({"ok": False, "error": "enter a name with at least 2 characters"}), 400
    if role not in {"Student", "Instructor"}:
        return jsonify({"ok": False, "error": "role must be Student or Instructor"}), 400
    current = _opencenter_lab_identity(create_local=False)
    if current and current.get("authenticated"):
        return jsonify({"ok": False, "error": "this browser is already identified by SSO"}), 409
    session["opencenter_manual_name"] = name
    session["opencenter_manual_role"] = role
    session["opencenter_manual_id"] = secrets.token_hex(12)
    session.pop("opencenter_local_learner", None)
    session.pop("opencenter_lab_id", None)
    session.pop("opencenter_lab_csrf", None)
    session.pop("opencenter_lab_identity", None)
    context = _opencenter_lab_context(create=True)
    assert context is not None
    return jsonify(
        {
            "ok": True,
            "learner": context["identity"]["display"],
            "role": context["identity"]["role"],
            "lab_id": context["short_id"],
            "cohort": context["identity"]["cohort"],
        }
    )


@app.delete("/api/opencenter/lab-session")
def reset_opencenter_lab_session():
    context = _opencenter_lab_context(create=False)
    if not context:
        return jsonify({"ok": False, "error": "lab session is not initialized"}), 401
    csrf = request.headers.get("X-OpenCenter-Lab-CSRF", "")
    if not secrets.compare_digest(str(context["csrf"]), str(csrf)):
        return jsonify({"ok": False, "error": "invalid lab session token"}), 403
    with _OPENCENTER_LAB_COMMAND_LOCK:
        process = _OPENCENTER_LAB_RUNNING.get(context["id"])
    if process and process.poll() is None:
        return jsonify({"ok": False, "error": "stop the running lab operation before reset"}), 409
    root = context["root"].resolve()
    try:
        root.relative_to(_OPENCENTER_LAB_BASE)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid lab workspace"}), 400
    shutil.rmtree(root)
    session.pop("opencenter_lab_id", None)
    session.pop("opencenter_lab_csrf", None)
    session.pop("opencenter_lab_identity", None)
    return jsonify({"ok": True, "reset": True})


def _opencenter_cohort_file(context: Dict[str, Any]) -> Path:
    cohort_root = (
        _OPENCENTER_LAB_BASE
        / "_cohorts"
        / str(context["identity"]["cohort_id"])
    ).resolve()
    cohort_root.relative_to(_OPENCENTER_LAB_BASE)
    cohort_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cohort_root, 0o700)
    except OSError:
        pass
    return cohort_root / "review.json"


def _opencenter_load_cohort(context: Dict[str, Any]) -> Dict[str, Any]:
    path = _opencenter_cohort_file(context)
    if not path.is_file():
        return {"results": {}, "feedback": []}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"results": {}, "feedback": []}
    if not isinstance(value, dict):
        return {"results": {}, "feedback": []}
    return {
        "results": value.get("results") if isinstance(value.get("results"), dict) else {},
        "feedback": value.get("feedback") if isinstance(value.get("feedback"), list) else [],
    }


def _opencenter_save_cohort(context: Dict[str, Any], value: Dict[str, Any]) -> None:
    path = _opencenter_cohort_file(context)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


@app.get("/api/opencenter/cohort-review")
def opencenter_cohort_review():
    context = _opencenter_lab_context(create=False)
    assert context is not None
    with _OPENCENTER_COHORT_LOCK:
        value = _opencenter_load_cohort(context)
    results = sorted(
        value["results"].values(),
        key=lambda item: str(item.get("learner") or "").casefold(),
    )
    feedback = sorted(
        value["feedback"],
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    return jsonify(
        {
            "ok": True,
            "cohort": context["identity"]["cohort"],
            "viewer_role": context["identity"]["role"],
            "results": results,
            "feedback": feedback[:250],
        }
    )


@app.post("/api/opencenter/lab-result")
def opencenter_publish_lab_result():
    context = _opencenter_lab_context(create=False)
    assert context is not None
    body = request.get_json(force=True, silent=True) or {}
    org = str(body.get("org") or "").strip().lower()
    cluster = str(body.get("cluster") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", org):
        return jsonify({"ok": False, "error": "invalid organization"}), 400
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", cluster):
        return jsonify({"ok": False, "error": "invalid cluster"}), 400
    try:
        completed = max(0, min(14, int(body.get("completed_checks") or 0)))
    except (TypeError, ValueError):
        completed = 0
    reported_readiness = (
        body.get("readiness") if isinstance(body.get("readiness"), dict) else {}
    )
    verified_readiness = _opencenter_lab_readiness(org, cluster)
    safe_readiness = {
        "validate_ok": bool(verified_readiness.get("validate_ok")),
        "changeme_ok": bool(verified_readiness.get("changeme_ok")),
        "pushed_ok": bool(verified_readiness.get("pushed_ok")),
        "deployment_verified": bool(reported_readiness.get("deployment_verified")),
    }
    # kind is the default target across every band: it needs only Docker, costs
    # nothing and creates no cloud resources, so a learner can finish a lab
    # without credentials. OpenStack stays available for the production flow.
    provider = str(body.get("provider") or "kind").lower()
    if provider not in {"openstack", "kind"}:
        provider = "kind"
    result = {
        "learner_id": context["identity"]["id"],
        "learner": context["identity"]["display"],
        "role": context["identity"]["role"],
        "lab_id": context["short_id"],
        "organization": org,
        "cluster": cluster,
        "provider": provider,
        "completed_checks": completed,
        "total_checks": 14,
        "readiness": safe_readiness,
        "status": "Completed" if completed == 14 and all(safe_readiness.values()) else "In progress",
        "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    with _OPENCENTER_COHORT_LOCK:
        value = _opencenter_load_cohort(context)
        value["results"][context["identity"]["id"]] = result
        _opencenter_save_cohort(context, value)
    return jsonify({"ok": True, "result": result})


@app.post("/api/opencenter/lab-feedback")
def opencenter_submit_lab_feedback():
    context = _opencenter_lab_context(create=False)
    assert context is not None
    body = request.get_json(force=True, silent=True) or {}
    kind = str(body.get("kind") or "").strip().lower()
    if kind not in {"improvement", "not_working", "question", "cli_defect"}:
        return jsonify(
            {
                "ok": False,
                "error": "choose improvement, not working, question, or cli_defect",
            }
        ), 400
    message = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(body.get("message") or "")).strip()
    if len(message) < 5 or len(message) > 2000:
        return jsonify({"ok": False, "error": "feedback must be 5 to 2000 characters"}), 400
    stage = re.sub(r"[^A-Za-z0-9 ._/-]", "", str(body.get("stage") or "General"))[:80]
    item = {
        "id": uuid4().hex,
        "kind": kind,
        "stage": stage or "General",
        "message": message,
        "author": context["identity"]["display"],
        "author_role": context["identity"]["role"],
        "lab_id": context["short_id"],
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }

    # A CLI defect carries the test bench's Finding shape (internal/e2e.Finding)
    # so a learner's report merges with the bench's own report.json instead of
    # living in a second, incompatible format. The classification is a closed
    # set on purpose: a release gate that cannot tell a provider outage from a
    # product defect will either block good builds or ship broken ones.
    if kind == "cli_defect":
        command = _clean_defect_text(body.get("command"), 300)
        expected = _clean_defect_text(body.get("expected"), 600)
        actual = _clean_defect_text(body.get("actual"), 600)
        if not command:
            return jsonify({"ok": False, "error": "name the command that misbehaved"}), 400
        if not expected or not actual:
            return jsonify(
                {
                    "ok": False,
                    "error": "a defect needs both what you expected and what happened",
                }
            ), 400
        category = str(body.get("category") or "Product defect").strip()
        if category not in _CLI_DEFECT_CATEGORIES:
            return jsonify(
                {
                    "ok": False,
                    "error": "category must be one of: " + ", ".join(_CLI_DEFECT_CATEGORIES),
                }
            ), 400
        environment = str(body.get("environment") or "emulated").strip().lower()
        if environment not in _CLI_DEFECT_ENVIRONMENTS:
            return jsonify(
                {
                    "ok": False,
                    "error": "environment must be one of: "
                             + ", ".join(_CLI_DEFECT_ENVIRONMENTS),
                }
            ), 400
        item.update(
            {
                "command": command,
                "environment": environment,
                "expected": expected,
                "actual": actual,
                "cause": _clean_defect_text(body.get("cause"), 600),
                "category": category,
                "regression": bool(body.get("regression")),
                "reproduce": _clean_defect_text(body.get("reproduce"), 400),
                "cli_version": _clean_defect_text(body.get("cli_version"), 120),
            }
        )
    with _OPENCENTER_COHORT_LOCK:
        value = _opencenter_load_cohort(context)
        value["feedback"].append(item)
        value["feedback"] = value["feedback"][-500:]
        _opencenter_save_cohort(context, value)
    return jsonify({"ok": True, "feedback": item})


@app.post("/api/opencenter/lab-feedback-answer")
def opencenter_answer_lab_feedback():
    """Instructor answer to a cohort question.

    The feedback id travels in the body rather than the path so this stays an
    exact-match entry in _OPENCENTER_LAB_PROTECTED_PATHS - the CSRF guard
    compares request.path literally and a /<id> segment would slip past it.
    """
    context = _opencenter_lab_context(create=False)
    assert context is not None
    if str(context["identity"]["role"] or "").strip().lower() != "instructor":
        return jsonify({"ok": False, "error": "only an instructor can answer"}), 403
    body = request.get_json(force=True, silent=True) or {}
    target = str(body.get("id") or "").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", target):
        return jsonify({"ok": False, "error": "invalid feedback id"}), 400
    answer = re.sub(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(body.get("answer") or "")
    ).strip()
    if len(answer) < 2 or len(answer) > 2000:
        return jsonify({"ok": False, "error": "answer must be 2 to 2000 characters"}), 400
    with _OPENCENTER_COHORT_LOCK:
        value = _opencenter_load_cohort(context)
        found = None
        for entry in value["feedback"]:
            if entry.get("id") == target:
                found = entry
                break
        if found is None:
            return jsonify({"ok": False, "error": "question not found"}), 404
        found["answer"] = answer
        found["answered_by"] = context["identity"]["display"]
        found["answered_at"] = (
            datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        )
        _opencenter_save_cohort(context, value)
    return jsonify({"ok": True, "feedback": found})


# ── openCenter CLI catalogue (ocdd- deep dive) ──────────────────────────────
# The deep-dive band is rendered from the test bench's own command catalogue
# rather than hand-written like the other bands. That file is generated from
# the CLI's help tree, so a lab built on it cannot drift from the binary it
# teaches - which is the whole point of a deep dive.
_CLI_CATALOG_CACHE: Dict[str, Any] = {"path": None, "mtime": None, "data": None}
_CLI_CATALOG_LOCK = threading.Lock()

# Only these fields reach the browser. The catalogue also carries a "binary"
# key holding the absolute path of whoever generated it (e.g.
# /home/<user>/openCenter-cli/bin/opencenter); that is host layout disclosure
# and no part of the lab needs it.
_CLI_COMMAND_FIELDS = (
    "id", "name", "task", "stage", "short", "usage", "needs",
    "mutating", "is_group", "ready",
)


def _cli_catalog_path() -> Optional[Path]:
    """Locate the bench's commands.json, or None when it is not installed."""
    configured = str(os.environ.get("OPENCENTER_CLI_CATALOG", "") or "").strip()
    candidates = [Path(configured)] if configured else []
    candidates += [
        Path(__file__).resolve().parent.parent / "fullopenclitestbench" / "config" / "commands.json",
        _OPENCENTER_SERVER_HOME / "fullopenclitestbench" / "config" / "commands.json",
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _load_cli_catalog() -> Optional[Dict[str, Any]]:
    """Read and reshape the catalogue, re-reading only when the file changes."""
    path = _cli_catalog_path()
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _CLI_CATALOG_LOCK:
        cached = _CLI_CATALOG_CACHE
        if cached["data"] is not None and cached["path"] == str(path) and cached["mtime"] == mtime:
            return cached["data"]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None

        environments = []
        for env in raw.get("environments") or []:
            if not isinstance(env, dict):
                continue
            commands = [
                {field: command.get(field) for field in _CLI_COMMAND_FIELDS}
                for command in (env.get("commands") or [])
                if isinstance(command, dict)
            ]
            environments.append(
                {
                    "id": str(env.get("id") or ""),
                    "name": str(env.get("name") or ""),
                    "detail": str(env.get("detail") or ""),
                    "cluster": str(env.get("cluster") or ""),
                    "fixture": str(env.get("fixture") or ""),
                    "commands": commands,
                }
            )
        data = {
            "version": str(raw.get("version") or ""),
            "org": str(raw.get("org") or "testbench"),
            "stage_order": [str(item) for item in (raw.get("stage_order") or [])],
            "environments": environments,
            "total_commands": raw.get("total_commands"),
        }
        _CLI_CATALOG_CACHE.update({"path": str(path), "mtime": mtime, "data": data})
        return data


@app.get("/api/opencenter/cli-catalog")
def opencenter_cli_catalog():
    """The command catalogue the deep-dive band renders itself from.

    Returns configured: false rather than an error when the bench is not
    installed, so the band can show a setup card instead of an empty page.
    """
    data = _load_cli_catalog()
    if data is None:
        return jsonify(
            {
                "ok": True,
                "configured": False,
                "hint": "Point OPENCENTER_CLI_CATALOG at the test bench's "
                        "config/commands.json, or clone fullopenclitestbench "
                        "next to this app.",
            }
        )
    return jsonify({"ok": True, "configured": True, **data})


# ── Learner-filed CLI defects ───────────────────────────────────────────────
# A learner's bug report and a bench finding are deliberately the same object:
# the fields below mirror internal/e2e.Finding in the test bench, so reports
# filed here merge with the bench's own report.json instead of living in a
# second, incompatible format.
_CLI_DEFECT_CATEGORIES = (
    "Product defect",
    "Regression",
    "Provider issue",
    "Environment issue",
    "Missing prerequisite",
    "Invalid configuration",
    "Expected injected failure",
    "Test Bench defect",
    "Cleanup defect",
)
_CLI_DEFECT_ENVIRONMENTS = ("emulated", "local", "kind", "real")


def _clean_defect_text(value: Any, limit: int) -> str:
    """Strip control characters and credential-shaped material, then bound it."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value or "")).strip()
    return _opencenter_log_redact(text)[:limit]


_OPENCENTER_LOG_FIELDS = (
    "record_type", "cohort", "lab_id", "learner", "role",
    "kind", "stage", "message", "answer", "answered_by",
    "organization", "cluster", "provider",
    "completed_checks", "total_checks", "status",
    # CLI deep dive: a cli_defect row is a bench Finding, so the export can be
    # read next to report.json instead of being reconciled with it by hand.
    "command", "environment", "expected", "actual", "cause",
    "category", "regression", "reproduce", "cli_version",
    "created_at", "answered_at", "updated_at",
)

_OPENCENTER_SECRET_PATTERN = re.compile(
    r"((?:password|passwd|secret|token|api[_-]?key|application_credential_secret)"
    r"\s*[:=]\s*)\S+",
    re.IGNORECASE,
)


def _opencenter_log_redact(value: Any) -> str:
    """Strip credential-shaped material before it leaves the lab as a file."""
    return _OPENCENTER_SECRET_PATTERN.sub(r"\1[REDACTED]", str(value or ""))


def _csv_cell(value: Any) -> str:
    """Render a safe spreadsheet cell without exporting raw probe output.

    Copied verbatim from the dashboard's r6_scan_appraisal so the training-log
    export keeps the same formula-injection guard. Inlined rather than imported:
    that module is the migration scanner, and nothing else here needs it.
    """
    if isinstance(value, (list, tuple)):
        value = " | ".join(str(item) for item in value)
    value = "" if value is None else str(value)
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        value = "'" + value
    return value


# Credential-shaped assignments in the two shapes an exported file can carry
# them: "key: value" (YAML, conf) and "KEY=value" (.env, shell, tfvars).
_EXPORT_REDACT_PATTERNS = (
    re.compile(
        r"(?im)^(\s*[^#\n]*(?:password|secret|token|private_key|api[_-]?key"
        r"|application_credential_secret)[^:=\n]*:\s*).*$"
    ),
    re.compile(
        r"(?im)^(\s*(?:export\s+)?[^#\s=]*(?:password|secret|token|private_key"
        r"|api[_-]?key)[^\s=]*\s*=\s*).*$"
    ),
)


def _redact_export_text(path: Path) -> str:
    """Blank credential-shaped assignments in a text file bound for an export."""
    text = path.read_text(encoding="utf-8", errors="replace")
    for pattern in _EXPORT_REDACT_PATTERNS:
        text = pattern.sub(r"\1REDACTED_FOR_TRAINING_EXPORT", text)
    return text


def _opencenter_training_log_rows(context: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten a cohort's published results and feedback into log rows."""
    with _OPENCENTER_COHORT_LOCK:
        value = _opencenter_load_cohort(context)
    cohort = context["identity"]["cohort"]
    rows: List[Dict[str, Any]] = []
    for item in value["results"].values():
        rows.append(
            {
                "record_type": "result",
                "cohort": cohort,
                "lab_id": item.get("lab_id", ""),
                "learner": item.get("learner", ""),
                "role": item.get("role", ""),
                "organization": item.get("organization", ""),
                "cluster": item.get("cluster", ""),
                "provider": item.get("provider", ""),
                "completed_checks": item.get("completed_checks", ""),
                "total_checks": item.get("total_checks", ""),
                "status": item.get("status", ""),
                "updated_at": item.get("updated_at", ""),
            }
        )
    for item in value["feedback"]:
        row = {
            "record_type": "defect" if item.get("kind") == "cli_defect" else "feedback",
            "cohort": cohort,
            "lab_id": item.get("lab_id", ""),
            "learner": item.get("author", ""),
            "role": item.get("author_role", ""),
            "kind": item.get("kind", ""),
            "stage": item.get("stage", ""),
            "message": _opencenter_log_redact(item.get("message")),
            "answer": _opencenter_log_redact(item.get("answer")),
            "answered_by": item.get("answered_by", ""),
            "created_at": item.get("created_at", ""),
            "answered_at": item.get("answered_at", ""),
        }
        if item.get("kind") == "cli_defect":
            # Already redacted on the way in; redact again on the way out so a
            # record written by an older build cannot bypass the guard.
            row.update(
                {
                    "command": _opencenter_log_redact(item.get("command")),
                    "environment": item.get("environment", ""),
                    "expected": _opencenter_log_redact(item.get("expected")),
                    "actual": _opencenter_log_redact(item.get("actual")),
                    "cause": _opencenter_log_redact(item.get("cause")),
                    "category": item.get("category", ""),
                    "regression": "yes" if item.get("regression") else "no",
                    "reproduce": _opencenter_log_redact(item.get("reproduce")),
                    "cli_version": item.get("cli_version", ""),
                }
            )
        rows.append(row)
    rows.sort(key=lambda row: str(row.get("created_at") or row.get("updated_at") or ""))
    return rows


@app.get("/api/opencenter/training-log")
def opencenter_training_log():
    context = _opencenter_lab_context(create=False)
    assert context is not None
    rows = _opencenter_training_log_rows(context)
    return jsonify(
        {
            "ok": True,
            "cohort": context["identity"]["cohort"],
            "viewer_role": context["identity"]["role"],
            "rows": rows,
            "counts": {
                "results": sum(1 for r in rows if r["record_type"] == "result"),
                "feedback": sum(1 for r in rows if r["record_type"] == "feedback"),
                "questions": sum(1 for r in rows if r.get("kind") == "question"),
                "unanswered": sum(
                    1
                    for r in rows
                    if r.get("kind") == "question" and not r.get("answer")
                ),
            },
        }
    )


@app.get("/api/opencenter/training-log.csv")
def opencenter_training_log_csv():
    context = _opencenter_lab_context(create=False)
    assert context is not None
    rows = _opencenter_training_log_rows(context)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(
        output, fieldnames=list(_OPENCENTER_LOG_FIELDS), extrasaction="ignore"
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({key: _csv_cell(row.get(key, "")) for key in _OPENCENTER_LOG_FIELDS})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    cohort_slug = re.sub(r"[^A-Za-z0-9]+", "-", str(context["identity"]["cohort"])).strip("-").lower()
    filename = f"training-feedback-{cohort_slug or 'cohort'}-{stamp}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.before_request
def protect_opencenter_training_lab():
    if request.path not in _OPENCENTER_LAB_PROTECTED_PATHS:
        return None
    context = _opencenter_lab_context(create=False)
    if not context:
        return jsonify({"ok": False, "error": "initialize an OpenCenter lab session first"}), 401
    supplied = request.headers.get("X-OpenCenter-Lab-CSRF", "") or request.args.get(
        "lab_token", ""
    )
    if not secrets.compare_digest(str(context["csrf"]), str(supplied)):
        return jsonify({"ok": False, "error": "invalid OpenCenter lab session token"}), 403
    return None


# ── Flex region / auth-url normalisation ────────────────────────────────────
def _extract_flex_region_slug_from_auth_url(auth_url: str) -> str:
    text = (auth_url or "").strip()
    if not text:
        return ""
    m = re.search(r"keystone\.api\.([a-z0-9-]+)\.rackspacecloud\.com", text, re.IGNORECASE)
    if not m:
        return ""
    return m.group(1).upper()


def normalize_flex_region(region: str, auth_url: str = "") -> str:
    raw = (region or "").strip() or _extract_flex_region_slug_from_auth_url(auth_url)
    raw = raw.upper()
    if not raw:
        return "IAD3"
    m = re.fullmatch(r"([A-Z]{3})(\d*)", raw)
    if not m:
        return raw
    code, suffix = m.groups()
    return f"{code}3" if suffix == "" else f"{code}{suffix}"


def short_flex_region(region: str, auth_url: str = "") -> str:
    canonical = normalize_flex_region(region, auth_url)
    m = re.fullmatch(r"([A-Z]{3})\d*", canonical)
    return m.group(1) if m else canonical


def normalize_flex_auth_url(auth_url: str, region: str = "") -> str:
    canonical_region = normalize_flex_region(region, auth_url)
    target_slug = canonical_region.lower()
    default_url = f"https://keystone.api.{target_slug}.rackspacecloud.com/v3/"
    raw = (auth_url or "").strip()
    if not raw:
        return default_url
    if re.fullmatch(r"[A-Za-z]{3}\d*", raw):
        return f"https://keystone.api.{normalize_flex_region(raw).lower()}.rackspacecloud.com/v3/"
    m = re.match(
        r"^(https?://keystone\.api\.)([a-z0-9-]+)(\.rackspacecloud\.com)(/.*)?$",
        raw,
        re.IGNORECASE,
    )
    if not m:
        return raw
    path = m.group(4) or "/v3/"
    if path in {"", "/"}:
        path = "/v3/"
    elif path == "/v3":
        path = "/v3/"
    return f"{m.group(1)}{target_slug}{m.group(3)}{path}"


# ── OpenStack helpers and the deploy-readiness gate ─────────────────────────
def _flex_project_session(org, cluster):
    """Token + regional endpoints from a cluster blueprint's app credential."""
    import requests as _rq
    import yaml as _yaml
    home = _opencenter_lab_home()
    bp = home / ".config" / "opencenter" / "clusters" / "blueprints" / org / cluster / (
        f"{cluster}-config.yaml"
    )
    with open(bp, encoding="utf-8") as config_file:
        cfg = _yaml.safe_load(config_file)
    osc = cfg["opencenter"]["infrastructure"]["cloud"]["openstack"]
    auth_url = _opencenter_lab_validate_remote_url(
        (osc.get("auth_url") or "").rstrip("/"), "Keystone endpoint"
    )
    token_url = auth_url + ("/auth/tokens" if auth_url.endswith("/v3") else "/v3/auth/tokens")
    tr = _rq.post(token_url, json={"auth": {"identity": {"methods": ["application_credential"],
        "application_credential": {"id": osc.get("application_credential_id"),
                                   "secret": osc.get("application_credential_secret")}}}}, timeout=20)
    if tr.status_code not in (200, 201):
        raise RuntimeError(f"Keystone auth failed ({tr.status_code})")
    region = (osc.get("region") or "").upper()
    eps = {}
    for svc in tr.json()["token"]["catalog"]:
        for endpoint in svc.get("endpoints", []):
            if (
                endpoint.get("interface") == "public"
                and endpoint.get("region", "").upper() == region
            ):
                eps[svc["type"]] = _opencenter_lab_validate_remote_url(
                    endpoint["url"].rstrip("/"), f"{svc['type']} endpoint"
                )
    return tr.headers.get("X-Subject-Token", ""), eps, osc


@app.post("/api/openstack/quota-check")
def openstack_quota_check():
    """Live free-vs-needed check of the target FLEX region for an OpenCenter cluster
    (3 masters + 2 workers + bastion, flavors from the blueprint, 3 floating IPs)."""
    import re as _re
    import requests as _rq
    body = request.get_json(force=True, silent=True) or {}
    org = (body.get("org") or "").strip()
    cluster = (body.get("cluster") or "").strip()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", org) or not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", cluster):
        return jsonify({"ok": False, "error": "invalid org/cluster"}), 400
    try:
        tok, eps, osc = _flex_project_session(org, cluster)
        hh = {"X-Auth-Token": tok}

        # needs from blueprint flavors (3 cp + 2 wn + 1 bastion)
        fl = {f["name"]: f for f in _rq.get(eps["compute"] + "/flavors/detail",
                                            headers=hh, timeout=20).json().get("flavors", [])}
        def spec(name):
            f = fl.get(name) or {}
            return f.get("vcpus", 0), f.get("ram", 0)
        counts = [(osc.get("flavor_master") or "gp.0.4.8", 3),
                  (osc.get("flavor_worker") or "gp.0.4.16", 2),
                  (osc.get("flavor_bastion") or "gp.0.2.4", 1)]
        need_cores = sum(spec(n)[0] * c for n, c in counts)
        need_ram_gb = sum(spec(n)[1] * c for n, c in counts) // 1024
        need_fip, need_inst = 3, 6

        lim = _rq.get(eps["compute"] + "/limits", headers=hh, timeout=20).json()["limits"]["absolute"]
        cores_free = lim.get("maxTotalCores", 0) - lim.get("totalCoresUsed", 0)
        ram_free_gb = (lim.get("maxTotalRAMSize", 0) - lim.get("totalRAMUsed", 0)) // 1024
        inst_free = lim.get("maxTotalInstances", 0) - lim.get("totalInstancesUsed", 0)

        fips = _rq.get(eps["network"] + "/v2.0/floatingips", headers=hh, timeout=20).json()["floatingips"]
        security_groups = _rq.get(eps["network"] + "/v2.0/security-groups",
                                  headers=hh, timeout=20).json().get("security_groups", [])
        ports = _rq.get(eps["network"] + "/v2.0/ports",
                        headers=hh, timeout=20).json().get("ports", [])
        q = _rq.get(eps["network"] + "/v2.0/quotas/" + (osc.get("project_id") or ""),
                    headers=hh, timeout=20).json()
        fip_quota = q.get("quota", {}).get("floatingip", 0)
        fip_free = fip_quota - len(fips)
        orphans = sum(1 for f in fips if f.get("port_id") is None and f.get("status") == "DOWN")

        # OpenCenter creates four role-scoped groups. Count only groups still missing for
        # this cluster so a resumed deployment reports its true additional quota need.
        required_sg_names = {f"{cluster}-{role}" for role in
                             ("bastion", "controlplane", "master", "worker")}
        existing_sg_names = {sg.get("name") for sg in security_groups}
        need_sg = len(required_sg_names - existing_sg_names)
        sg_quota = q.get("quota", {}).get("security_group", 0)
        sg_unlimited = sg_quota == -1
        sg_free = "unlimited" if sg_unlimited else sg_quota - len(security_groups)
        sg_ok = sg_unlimited or sg_free >= need_sg
        sg_note = (f"{len(security_groups)}/unlimited used" if sg_unlimited else
                   f"{len(security_groups)}/{sg_quota} used")

        rows = [
            {"resource": "Floating IPs", "free": fip_free, "need": need_fip,
             "ok": fip_free >= need_fip, "note": f"{orphans} orphaned (reclaimable)" if orphans else ""},
            {"resource": "Security Groups", "free": sg_free, "need": need_sg,
             "ok": sg_ok, "note": sg_note},
            {"resource": "vCPU cores", "free": cores_free, "need": need_cores, "ok": cores_free >= need_cores,
             "note": f"{lim.get('totalCoresUsed')}/{lim.get('maxTotalCores')} used"},
            {"resource": "RAM (GB)", "free": ram_free_gb, "need": need_ram_gb, "ok": ram_free_gb >= need_ram_gb,
             "note": f"{lim.get('totalRAMUsed', 0)//1024}/{lim.get('maxTotalRAMSize', 0)//1024} GB used"},
            {"resource": "Instances", "free": inst_free, "need": need_inst, "ok": inst_free >= need_inst,
             "note": f"{lim.get('totalInstancesUsed')}/{lim.get('maxTotalInstances')} used"},
        ]
        deletable_security_groups = []
        for sg in security_groups:
            if sg.get("name", "").strip().lower() == "default":
                continue
            sg_id = sg.get("id")
            deletable_security_groups.append({
                "id": sg_id,
                "name": sg.get("name") or sg_id,
                "attached_ports": sum(sg_id in (port.get("security_groups") or []) for port in ports),
            })
        deletable_security_groups.sort(key=lambda item: item["name"].lower())
        return jsonify({"ok": all(r["ok"] for r in rows), "rows": rows, "orphaned_fips": orphans,
                        "security_groups": deletable_security_groups,
                        "region": (osc.get("region") or "").upper()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/openstack/force-delete-security-group")
def openstack_force_delete_security_group():
    """Detach one explicitly selected non-default security group from all ports, then delete it."""
    import re as _re
    import requests as _rq
    body = request.get_json(force=True, silent=True) or {}
    org = (body.get("org") or "").strip()
    cluster = (body.get("cluster") or "").strip()
    sg_id = (body.get("security_group_id") or "").strip().lower()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", org) or not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", cluster):
        return jsonify({"ok": False, "error": "invalid org/cluster"}), 400
    if not _re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", sg_id):
        return jsonify({"ok": False, "error": "invalid security group ID"}), 400
    try:
        tok, eps, _osc = _flex_project_session(org, cluster)
        hh = {"X-Auth-Token": tok}
        network = eps["network"] + "/v2.0"
        sg_response = _rq.get(f"{network}/security-groups/{sg_id}", headers=hh, timeout=20)
        if sg_response.status_code == 404:
            return jsonify({"ok": False, "error": "security group no longer exists"}), 404
        sg_response.raise_for_status()
        sg = sg_response.json().get("security_group") or {}
        sg_name = (sg.get("name") or "").strip()
        if sg_name.lower() == "default":
            return jsonify({"ok": False, "error": "the default security group is protected and cannot be deleted"}), 400

        ports_response = _rq.get(f"{network}/ports", headers=hh, timeout=20)
        ports_response.raise_for_status()
        attached_ports = [port for port in ports_response.json().get("ports", [])
                          if sg_id in (port.get("security_groups") or [])]
        detached = 0
        for port in attached_ports:
            remaining = [group_id for group_id in (port.get("security_groups") or []) if group_id != sg_id]
            update = _rq.put(f"{network}/ports/{port['id']}", headers=hh,
                             json={"port": {"security_groups": remaining}}, timeout=20)
            update.raise_for_status()
            detached += 1

        deleted = _rq.delete(f"{network}/security-groups/{sg_id}", headers=hh, timeout=20)
        deleted.raise_for_status()
        return jsonify({"ok": True, "deleted": sg_name or sg_id, "detached_ports": detached})
    except _rq.HTTPError as e:
        response = e.response
        detail = ""
        if response is not None:
            try:
                detail = response.json().get("NeutronError", {}).get("message", "")
            except Exception:
                detail = ""
        return jsonify({"ok": False, "error": detail or str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/openstack/free-fips")
def openstack_free_fips():
    """Release orphaned floating IPs (DOWN + unattached) - the only resource that is
    safe to reclaim automatically. Freeing RAM/cores would mean deleting VMs."""
    import re as _re
    import requests as _rq
    body = request.get_json(force=True, silent=True) or {}
    org = (body.get("org") or "").strip()
    cluster = (body.get("cluster") or "").strip()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", org) or not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", cluster):
        return jsonify({"ok": False, "error": "invalid org/cluster"}), 400
    try:
        tok, eps, _osc = _flex_project_session(org, cluster)
        hh = {"X-Auth-Token": tok}
        fips = _rq.get(eps["network"] + "/v2.0/floatingips", headers=hh, timeout=20).json()["floatingips"]
        freed = 0
        for f in fips:
            if f.get("port_id") is None and f.get("status") == "DOWN":
                d = _rq.delete(eps["network"] + "/v2.0/floatingips/" + f["id"], headers=hh, timeout=20)
                if d.status_code in (202, 204):
                    freed += 1
        return jsonify({"ok": True, "freed": freed})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/opencenter/deploy-readiness")
def opencenter_deploy_readiness():
    """Verify the three deploy-gate facts server-side: validate passes,
    no CHANGEME in the cluster overlay, GitOps repo committed and pushed."""
    import re as _re
    body = request.get_json(force=True, silent=True) or {}
    org = (body.get("org") or "").strip()
    cluster = (body.get("cluster") or "").strip()
    if not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", org) or not _re.fullmatch(r"[a-z0-9][a-z0-9-]*", cluster):
        return jsonify({"ok": False, "error": "invalid org/cluster"}), 400
    return jsonify(_opencenter_lab_readiness(org, cluster))


def _opencenter_lab_readiness(org: str, cluster: str) -> Dict[str, Any]:
    home = _opencenter_lab_home()
    repo = home / ".config" / "opencenter" / "clusters" / "gitops" / org
    overlay = repo / "applications" / "overlays" / cluster
    result = {
        "ok": False,
        "validate_ok": False,
        "changeme_ok": False,
        "pushed_ok": False,
        "detail": {},
    }

    # 1. no CHANGEME anywhere in the cluster overlay (secrets are SOPS-encrypted, so
    #    any plaintext CHANGEME here would really ship to the cluster)
    hits = 0
    for root, _dirs, files in os.walk(str(overlay)):
        for f in files:
            try:
                with open(os.path.join(root, f), "r", errors="ignore") as fh:
                    if "CHANGEME" in fh.read():
                        hits += 1
            except OSError:
                pass
    result["changeme_ok"] = overlay.is_dir() and hits == 0
    result["detail"]["changeme_hits"] = hits

    # 2. repo clean and nothing unpushed
    try:
        st = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=20,
            env=_opencenter_lab_env(home),
        )
        ahead = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--count", "@{u}..HEAD"],
            capture_output=True,
            text=True,
            timeout=20,
            env=_opencenter_lab_env(home),
        )
        result["pushed_ok"] = (st.returncode == 0 and not st.stdout.strip()
                               and ahead.returncode == 0 and ahead.stdout.strip() == "0")
        result["detail"]["git_dirty"] = bool(st.stdout.strip())
        result["detail"]["ahead"] = ahead.stdout.strip()
    except Exception as e:
        result["detail"]["git_error"] = str(e)

    # 3. offline validate via the CLI
    try:
        env = _opencenter_lab_env(home)
        keys = sorted(
            (home / ".config" / "opencenter" / "clusters" / "secrets").glob(
                "*/*/age/keys/*.txt"
            )
        )
        if keys:
            key_file = home / ".config" / "opencenter" / ".all-age-keys.txt"
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key_file.write_text(
                "".join(key.read_text(encoding="utf-8", errors="ignore") for key in keys),
                encoding="utf-8",
            )
            os.chmod(key_file, 0o600)
            env["SOPS_AGE_KEY_FILE"] = str(key_file)
        vr = subprocess.run(
            ["opencenter", "cluster", "validate", f"{org}/{cluster}"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(home),
            env=env,
        )
        result["validate_ok"] = vr.returncode == 0
        result["detail"]["validate_tail"] = (vr.stdout or vr.stderr)[-300:]
    except Exception as e:
        result["detail"]["validate_error"] = str(e)

    result["ok"] = bool(
        result["validate_ok"] and result["changeme_ok"] and result["pushed_ok"]
    )
    return result


@app.post("/api/openstack/ensure-appcred")
def openstack_ensure_appcred():
    """Create an OpenStack application credential from password auth.

    Deploy (OpenTofu) only supports app-credential auth, but the dashboard's
    default auth type is password - this bridges the two automatically.
    """
    import requests as _rq
    import time as _t
    body = request.get_json(force=True, silent=True) or {}
    region = normalize_flex_region(str(body.get("region") or ""), str(body.get("auth_url") or ""))
    auth_url = normalize_flex_auth_url(str(body.get("auth_url") or ""), region).rstrip("/")
    if not auth_url:
        return jsonify({"ok": False, "error": "missing auth_url"}), 400
    try:
        auth_url = _opencenter_lab_validate_remote_url(auth_url, "Keystone endpoint")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    token_url = auth_url + ("/auth/tokens" if auth_url.endswith("/v3") else "/v3/auth/tokens")
    user = {"name": body.get("username", ""), "password": body.get("password", ""),
            "domain": {"name": body.get("user_domain_name") or "Default"}}
    auth_body = {"auth": {"identity": {"methods": ["password"], "password": {"user": user}}}}
    if body.get("project_id"):
        auth_body["auth"]["scope"] = {"project": {"id": body["project_id"]}}
    try:
        tr = _rq.post(token_url, json=auth_body, timeout=20)
        if tr.status_code not in (200, 201):
            return jsonify({"ok": False, "error": f"Keystone auth failed ({tr.status_code}): {tr.text[:200]}"}), 502
        token = tr.headers.get("X-Subject-Token", "")
        uid = tr.json().get("token", {}).get("user", {}).get("id", "")
        if not uid:
            return jsonify({"ok": False, "error": "no user id in token response"}), 502
        name = f"opencenter-{(body.get('cluster') or 'cluster').strip()}-{region.lower()}-{int(_t.time())}"
        base = auth_url if auth_url.endswith("/v3") else auth_url + "/v3"
        cr = _rq.post(f"{base}/users/{uid}/application_credentials",
                      headers={"X-Auth-Token": token},
                      json={"application_credential": {"name": name,
                            "description": "created by OSPC2FLEX mission control"}},
                      timeout=20)
        if cr.status_code not in (200, 201):
            return jsonify({"ok": False, "error": f"app credential create failed ({cr.status_code}): {cr.text[:200]}"}), 502
        ac = cr.json().get("application_credential", {})
        return jsonify({"ok": True, "id": ac.get("id"), "secret": ac.get("secret"), "name": name, "region": region, "auth_url": auth_url + "/"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/openstack/networks")
def openstack_networks():
    """Auto-detect network/subnet IDs via the OpenStack REST API (Keystone -> Neutron).

    No openstack CLI needed. Supports password and application-credential auth.
    """
    import requests as _rq
    body = request.get_json(force=True, silent=True) or {}
    region = normalize_flex_region(str(body.get("region") or ""), str(body.get("auth_url") or ""))
    auth_url = normalize_flex_auth_url(str(body.get("auth_url") or ""), region).rstrip("/")
    if not auth_url:
        return jsonify({"error": "missing auth_url"}), 400
    try:
        auth_url = _opencenter_lab_validate_remote_url(auth_url, "Keystone endpoint")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    # Keystone v3 token URL
    token_url = auth_url + ("/auth/tokens" if auth_url.endswith("/v3") else "/v3/auth/tokens")

    # Build identity payload for password or app-credential auth
    cred_id = body.get("application_credential_id")
    cred_secret = body.get("application_credential_secret")
    if cred_id and cred_secret:
        identity = {"methods": ["application_credential"],
                    "application_credential": {"id": cred_id, "secret": cred_secret}}
        auth_body = {"auth": {"identity": identity}}
    else:
        user = {"name": body.get("username", ""),
                "password": body.get("password", ""),
                "domain": {"name": body.get("user_domain_name") or "Default"}}
        identity = {"methods": ["password"], "password": {"user": user}}
        scope = None
        if body.get("project_id"):
            scope = {"project": {"id": body["project_id"]}}
        auth_body = {"auth": {"identity": identity}}
        if scope:
            auth_body["auth"]["scope"] = scope

    result = {"external_network_id": None, "network_id": None, "subnet_id": None}
    try:
        tr = _rq.post(token_url, json=auth_body, timeout=20)
        if tr.status_code not in (200, 201):
            return jsonify({"error": f"Keystone auth failed ({tr.status_code}): {tr.text[:200]}"}), 502
        token = tr.headers.get("X-Subject-Token", "")
        catalog = tr.json().get("token", {}).get("catalog", [])
        # Find Neutron (network) public endpoint for the region
        neutron = None
        for svc in catalog:
            if svc.get("type") == "network":
                eps = svc.get("endpoints", [])
                pick = ([e for e in eps if e.get("interface") == "public" and (not region or e.get("region") == region)]
                        or [e for e in eps if e.get("interface") == "public"])
                if pick:
                    neutron = _opencenter_lab_validate_remote_url(
                        pick[0]["url"].rstrip("/"), "Neutron endpoint"
                    )
                    break
        if not neutron:
            return jsonify({"error": "no Neutron endpoint in catalog"}), 502
        hdr = {"X-Auth-Token": token}
        nets = _rq.get(neutron + "/v2.0/networks", headers=hdr, timeout=20).json().get("networks", [])
        for n in nets:
            if n.get("router:external") or "PUBLIC" in (n.get("name") or "").upper():
                result["external_network_id"] = result["external_network_id"] or n.get("id")
            elif not result["network_id"]:
                result["network_id"] = n.get("id")
        # Prefer subnet belonging to the chosen tenant network
        subs = _rq.get(neutron + "/v2.0/subnets", headers=hdr, timeout=20).json().get("subnets", [])
        if result["network_id"]:
            match = [s for s in subs if s.get("network_id") == result["network_id"]]
            if match:
                result["subnet_id"] = match[0].get("id")
        if not result["subnet_id"] and subs:
            result["subnet_id"] = subs[0].get("id")
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(result)


# ── Clusters, bundles, command runner, openrc config ────────────────────────
@app.get("/api/opencenter/clusters")
def list_opencenter_clusters():
    """List immutable organization/cluster pairs from configured blueprints.

    Supplying ``org`` keeps the original filtered response for API consumers,
    while ``pairs`` always exposes the authoritative ownership relationship.
    """
    requested_org = str(request.args.get("org") or "").strip().lower()
    name_pattern = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if requested_org and not re.fullmatch(name_pattern, requested_org):
        return jsonify({"ok": False, "error": "Invalid organization name"}), 400

    home = _opencenter_lab_home()
    blueprint_root = home / ".config" / "opencenter" / "clusters" / "blueprints"
    pairs = []
    if blueprint_root.is_dir():
        for org_entry in sorted(blueprint_root.iterdir(), key=lambda entry: entry.name):
            if not org_entry.is_dir() or not re.fullmatch(name_pattern, org_entry.name):
                continue
            for cluster_entry in sorted(org_entry.iterdir(), key=lambda entry: entry.name):
                if cluster_entry.is_dir() and re.fullmatch(name_pattern, cluster_entry.name):
                    pairs.append(
                        {"organization": org_entry.name, "cluster": cluster_entry.name}
                    )

    active_org = ""
    active_cluster = ""
    active_path = home / ".config" / "opencenter" / "clusters" / ".active"
    try:
        active_value = active_path.read_text(encoding="utf-8").strip().splitlines()[0]
        if "/" in active_value:
            active_org, active_cluster = active_value.split("/", 1)
    except (OSError, IndexError):
        pass

    response_org = requested_org or active_org or "my-org"
    clusters = [
        pair["cluster"] for pair in pairs if pair["organization"] == response_org
    ]
    active_pair = (
        {"organization": active_org, "cluster": active_cluster}
        if any(
            pair["organization"] == active_org and pair["cluster"] == active_cluster
            for pair in pairs
        )
        else None
    )
    return jsonify(
        {
            "ok": True,
            "organization": response_org,
            "clusters": clusters,
            "pairs": pairs,
            "active_cluster": active_cluster if active_org == response_org else "",
            "active_pair": active_pair,
        }
    )


@app.get("/api/opencenter/export-bundle")
def opencenter_export_bundle():
    """Export a learner-safe handoff bundle without cloud or Git credentials."""
    import io as _io, zipfile as _zip
    from flask import send_file
    org = str(request.args.get("org") or "").strip().lower()
    cluster = str(request.args.get("cluster") or "").strip().lower()
    name_pattern = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not re.fullmatch(name_pattern, org) or not re.fullmatch(name_pattern, cluster):
        return jsonify({"ok": False, "error": "org and cluster required"}), 400
    root = _opencenter_lab_home() / ".config" / "opencenter"
    targets = [
        root / "clusters" / "blueprints" / org / cluster,
        root / "clusters" / "gitops" / org,
    ]
    buf = _io.BytesIO()
    count = 0

    def scrub(value, key=""):
        lowered = str(key).lower()
        if any(marker in lowered for marker in ("password", "secret", "token", "private_key")):
            return "REDACTED_FOR_TRAINING_EXPORT"
        if isinstance(value, dict):
            return {item_key: scrub(item_value, item_key) for item_key, item_value in value.items()}
        if isinstance(value, list):
            return [scrub(item, key) for item in value]
        return value

    # OpenCenter keeps SSH keys, the age key and the Git token outside the two
    # exported trees, so nothing below should ever match. These two guards are
    # here because the bundle asserts credentials_included: false, and that
    # claim should hold even if a future generator drops a key somewhere new -
    # a wrong "safe to share" label is worse than a missing file.
    def _looks_like_key_file(path: Path) -> bool:
        name = path.name.lower()
        if name in {"known_hosts", "authorized_keys"} or name.startswith("id_"):
            return True
        if path.suffix.lower() in {".pem", ".key", ".ppk", ".p12", ".pfx", ".age", ".agekey"}:
            return True
        return "ssh" in [part.lower() for part in path.parts]

    def _contains_key_material(path: Path) -> bool:
        try:
            with path.open("rb") as fh:
                head = fh.read(4096)
        except OSError:
            return True  # unreadable: leave it out rather than guess
        return bool(
            re.search(
                rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|PuTTY-User-Key-File|"
                rb"^ssh-(?:rsa|ed25519|dss) AAAA",
                head,
                re.MULTILINE,
            )
        )

    # The YAML branch parses and scrubs by key name; every other text format has
    # to fall back to the line regex rather than being written through untouched.
    scrubbable_suffixes = {
        ".json", ".env", ".txt", ".sh", ".conf", ".cfg", ".ini",
        ".properties", ".tfvars", ".toml", ".md",
    }

    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as zf:
        for t in targets:
            if t.is_dir():
                for f in sorted(t.rglob("*")):
                    if (
                        not f.is_file()
                        or ".git" in f.parts
                        or f.stat().st_size > 2 * 1024 * 1024
                    ):
                        continue
                    archive_name = str(f.relative_to(root))
                    if _looks_like_key_file(f) or _contains_key_material(f):
                        continue
                    suffix = f.suffix.lower()
                    if suffix in {".yaml", ".yml"}:
                        try:
                            parsed = _yaml.safe_load(f.read_text(encoding="utf-8"))
                            rendered = _yaml.safe_dump(
                                scrub(parsed), sort_keys=False, default_flow_style=False
                            )
                            zf.writestr(archive_name, rendered)
                        except Exception:
                            zf.writestr(archive_name, _redact_export_text(f))
                    elif suffix in scrubbable_suffixes:
                        zf.writestr(archive_name, _redact_export_text(f))
                    else:
                        zf.write(f, archive_name)
                    count += 1
        zf.writestr(
            "TRAINING-LAB-EXPORT.json",
            json.dumps(
                {
                    "organization": org,
                    "cluster": cluster,
                    "credentials_included": False,
                    "purpose": "OpenCenter training handoff; add credentials in the destination lab",
                },
                indent=2,
            ),
        )
        count += 1
    if not count:
        return jsonify({"ok": False, "error": "no files found for %s/%s" % (org, cluster)}), 404
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name="opencenter-bundle-%s-%s.zip" % (org, cluster),
                     mimetype="application/zip")


@app.post("/api/opencenter/restore-bundle")
def opencenter_restore_bundle():
    """Restore a bounded training export into only this learner's lab workspace."""
    import io as _io, zipfile as _zip
    f = request.files.get("bundle")
    if not f:
        return jsonify({"ok": False, "error": "no bundle file uploaded"}), 400
    max_upload = 10 * 1024 * 1024
    payload = f.stream.read(max_upload + 1)
    if len(payload) > max_upload:
        return jsonify({"ok": False, "error": "training bundle exceeds 10 MB"}), 413
    root = _opencenter_lab_home() / ".config" / "opencenter"
    try:
        zf = _zip.ZipFile(_io.BytesIO(payload))
    except _zip.BadZipFile:
        return jsonify({"ok": False, "error": "not a valid zip"}), 400
    members = [member for member in zf.infolist() if not member.is_dir()]
    if len(members) > 200 or sum(member.file_size for member in members) > 25 * 1024 * 1024:
        return jsonify({"ok": False, "error": "training bundle expands beyond safe limits"}), 413
    restored = []
    allowed_prefixes = ("clusters/blueprints/", "clusters/gitops/")
    for m in members:
        name = m.filename.replace("\\", "/")
        if (
            name.startswith("/")
            or ".." in name.split("/")
            or not name.startswith(allowed_prefixes)
            or "/.git/" in "/" + name
        ):
            return jsonify({"ok": False, "error": "unsafe path in zip: %s" % name}), 400
        dest = (root / name).resolve()
        try:
            dest.relative_to(root.resolve())
        except ValueError:
            return jsonify({"ok": False, "error": "unsafe path in zip: %s" % name}), 400
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp_dest = dest.with_suffix(dest.suffix + ".upload")
        with zf.open(m) as srcf, open(temp_dest, "wb") as out:
            shutil.copyfileobj(srcf, out, length=64 * 1024)
        os.replace(temp_dest, dest)
        restored.append(name)
    return jsonify({"ok": True, "restored": len(restored), "files": restored[:50]})


@app.route("/api/stream/run-cmd-disabled", methods=["GET"])
def legacy_stream_run_cmd_disabled():
    return jsonify({"ok": False, "error": "legacy command streaming is disabled"}), 410



@app.post("/api/stream/run-cmd")
def stream_run_cmd():
    body = request.get_json(force=True, silent=True) or {}
    cmd = str(body.get("cmd") or "").strip()
    command_id = str(body.get("command_id") or "").strip()
    if not cmd:
        return jsonify({"ok": False, "error": "no cmd"}), 400
    cmd = cmd.replace(str(_OPENCENTER_SERVER_HOME), "$HOME")
    allowed, reason = _opencenter_lab_command_policy(command_id, cmd)
    if not allowed:
        return jsonify({"ok": False, "error": reason}), 403
    cmd = _opencenter_inject_kubectl_timeout(cmd)
    context = _opencenter_lab_context(create=False)
    assert context is not None
    with _OPENCENTER_LAB_COMMAND_LOCK:
        current = _OPENCENTER_LAB_RUNNING.get(context["id"])
        if current and current.poll() is None:
            return jsonify({"ok": False, "error": "this lab already has a running operation"}), 409
    if not _OPENCENTER_LAB_CAPACITY.acquire(blocking=False):
        return jsonify({"ok": False, "error": "training lab is at command capacity; retry shortly"}), 429

    is_deploy = bool(re.search(r"\bopencenter\s+cluster\s+deploy\b", cmd))
    if is_deploy:
        pairs = re.findall(
            r"\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)/"
            r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\b",
            cmd,
        )
        if not pairs:
            _OPENCENTER_LAB_CAPACITY.release()
            return jsonify(
                {"ok": False, "error": "deployment must name the organization/cluster"}
            ), 400
        readiness = _opencenter_lab_readiness(*pairs[-1])
        if not readiness["ok"]:
            _OPENCENTER_LAB_CAPACITY.release()
            return jsonify(
                {
                    "ok": False,
                    "error": "server readiness gate blocked deployment",
                    "readiness": readiness,
                }
            ), 409

    home = context["home"]
    rootfs = context["rootfs"]
    if not _OPENCENTER_LAB_SANDBOX.is_file():
        _OPENCENTER_LAB_CAPACITY.release()
        return jsonify({"ok": False, "error": "training sandbox helper is unavailable"}), 503
    namespace_enabled = os.environ.get(
        "OPENCENTER_TRAINING_NAMESPACE_SANDBOX", "0"
    ).strip().lower() in {"1", "true", "yes"}
    if namespace_enabled:
        process_args = [
            "/usr/bin/unshare",
            "--user",
            "--map-root-user",
            "--mount",
            "--pid",
            "--fork",
            str(_OPENCENTER_LAB_SANDBOX),
            str(rootfs),
            str(home),
            str(_OPENCENTER_SERVER_HOME),
            str(BASE_DIR / "scripts"),
            cmd,
        ]
    else:
        process_args = ["/bin/bash", "--noprofile", "--norc", "-lc", cmd]
    try:
        proc = subprocess.Popen(
            process_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            stdin=subprocess.DEVNULL,
            cwd=str(home),
            env=_opencenter_lab_env(home),
            start_new_session=True,
        )
    except Exception as exc:
        _OPENCENTER_LAB_CAPACITY.release()
        return jsonify({"ok": False, "error": f"could not start training operation: {exc}"}), 500
    with _OPENCENTER_LAB_COMMAND_LOCK:
        _OPENCENTER_LAB_RUNNING[context["id"]] = proc

    timeout_seconds = max(
        30,
        int(
            os.environ.get(
                "OPENCENTER_TRAINING_DEPLOY_TIMEOUT_SECONDS"
                if is_deploy
                else "OPENCENTER_TRAINING_COMMAND_TIMEOUT_SECONDS",
                "5400" if is_deploy else "600",
            )
        ),
    )

    def stop_timed_out_process():
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass

    timeout_timer = threading.Timer(timeout_seconds, stop_timed_out_process)
    timeout_timer.daemon = True
    timeout_timer.start()
    secret_pattern = re.compile(
        r"(?i)((?:password|secret|token|application_credential_secret)\s*[:=]\s*)\S+"
    )

    def generate():
        try:
            assert proc.stdout is not None
            for line in iter(proc.stdout.readline, ""):
                if line:
                    safe_line = secret_pattern.sub(r"\1[REDACTED]", line.rstrip())
                    safe_line = re.sub(
                        r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+",
                        r"\1 [REDACTED]",
                        safe_line,
                    )
                    yield f"data: {safe_line}\n\n"
            proc.wait()
            yield f"data: [EXIT {proc.returncode}]\n\n"
        except Exception as exc:
            yield f"data: [ERROR] {exc}\n\n"
        finally:
            timeout_timer.cancel()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
            with _OPENCENTER_LAB_COMMAND_LOCK:
                _OPENCENTER_LAB_RUNNING.pop(context["id"], None)
            _OPENCENTER_LAB_CAPACITY.release()

    response = Response(stream_with_context(generate()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    return response


@app.post("/api/openrc/patch-config")
def patch_config_file():
    """Patch dot-path fields in the OpenCenter YAML config."""
    body = request.get_json(force=True, silent=True) or {}
    cfg_path = (body.get("path") or "").strip()
    fields = body.get("fields") or {}
    delete_fields = body.get("delete_fields") or []
    git_auth_mode = str(body.get("git_auth_mode") or "").strip().lower()
    ensure_opencenter_credentials = bool(body.get("ensure_opencenter_credentials"))
    disable_services = body.get("disable_services") or []
    enable_services  = body.get("enable_services")  or []
    if not cfg_path:
        return jsonify({"ok": False, "error": "no path"}), 400
    try:
        import yaml
        cfg_path = str(_opencenter_lab_resolve_path(cfg_path))

        def set_nested(root, dotted_path, value):
            cur = root
            parts = [p for p in str(dotted_path).split(".") if p]
            for part in parts[:-1]:
                nxt = cur.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[part] = nxt
                cur = nxt
            if not parts:
                return False
            leaf = parts[-1]
            changed = cur.get(leaf) != value
            cur[leaf] = value
            return changed

        def get_nested(root, dotted_path):
            cur = root
            for part in [p for p in str(dotted_path).split(".") if p]:
                if not isinstance(cur, dict) or part not in cur:
                    return None
                cur = cur[part]
            return cur

        def delete_nested(root, dotted_path):
            cur = root
            parts = [p for p in str(dotted_path).split(".") if p]
            for part in parts[:-1]:
                if not isinstance(cur, dict):
                    return False
                cur = cur.get(part)
            if not parts or not isinstance(cur, dict) or parts[-1] not in cur:
                return False
            del cur[parts[-1]]
            return True

        os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
        else:
            existing = ""

        data = yaml.safe_load(existing) if existing.strip() else {}
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "config root must be a YAML mapping"}), 400

        patched = 0
        # Repair older dashboard writes that OpenCenter v2 rejects during cluster use.
        for invalid_path in (
            "opencenter.infrastructure.cloud.openstack.username",
            "opencenter.infrastructure.cloud.openstack.password",
        ):
            if delete_nested(data, invalid_path):
                patched += 1

        root_services = data.get("services")
        if isinstance(root_services, dict):
            current_services = get_nested(data, "opencenter.services")
            if not isinstance(current_services, dict):
                current_services = {}
                set_nested(data, "opencenter.services", current_services)
            for svc_name, svc_cfg in root_services.items():
                if svc_name not in current_services:
                    current_services[svc_name] = svc_cfg
            if delete_nested(data, "services"):
                patched += 1

        for dot_path, value in fields.items():
            if value is None or value == "":
                continue
            if set_nested(data, dot_path, value):
                patched += 1

        for dot_path in delete_fields:
            if delete_nested(data, str(dot_path)):
                patched += 1

        # GitOps auth is mutually exclusive in the OpenCenter v2 schema. Cluster
        # init defaults to HTTPS/token, so selecting SSH in the dashboard must also
        # remove that default token block; merely adding auth.ssh leaves validation
        # with two auth methods (or with the old HTTPS URL).
        if git_auth_mode:
            if git_auth_mode not in {"ssh", "token"}:
                return jsonify({"ok": False, "error": "git_auth_mode must be ssh or token"}), 400
            opposite = (
                "opencenter.gitops.auth.token"
                if git_auth_mode == "ssh"
                else "opencenter.gitops.auth.ssh"
            )
            if delete_nested(data, opposite):
                patched += 1
            repo_path = "opencenter.gitops.repository.url"
            repo_url = str(get_nested(data, repo_path) or "").strip()
            if git_auth_mode == "ssh":
                web_match = re.match(r"^https?://([^/]+)/(.+)$", repo_url, re.IGNORECASE)
                scp_match = re.match(r"^git@([^:]+):(.+)$", repo_url, re.IGNORECASE)
                if web_match:
                    repo_url = f"ssh://git@{web_match.group(1)}/{web_match.group(2)}"
                elif scp_match:
                    repo_url = f"ssh://git@{scp_match.group(1)}/{scp_match.group(2)}"
            elif git_auth_mode == "token":
                ssh_match = re.match(r"^ssh://(?:git@)?([^/]+)/(.+)$", repo_url, re.IGNORECASE)
                if ssh_match:
                    repo_url = f"https://{ssh_match.group(1)}/{ssh_match.group(2)}"
                # The dashboard deliberately uses a permission-restricted token
                # file. Remove cluster-init's inline CHANGEME (or any stale
                # inline token) so the configuration has one authoritative
                # credential source and never persists a PAT in YAML.
                token_file = str(
                    get_nested(data, "opencenter.gitops.auth.token.token_file") or ""
                ).strip()
                if token_file and delete_nested(data, "opencenter.gitops.auth.token.token"):
                    patched += 1
            if not repo_url:
                return jsonify({
                    "ok": False,
                    "error": "GitOps repository URL is required before validation",
                }), 400
            if repo_url and set_nested(data, repo_path, repo_url):
                patched += 1

        generated_credentials = []
        if ensure_opencenter_credentials:
            # Headlamp is part of the generated platform and its OIDC secret cannot
            # remain CHANGEME. Generate it server-side so it never has to be entered
            # into or exposed by the browser form.
            import secrets as _secrets
            headlamp_path = "secrets.headlamp.oidc_client_secret"
            headlamp_secret = str(get_nested(data, headlamp_path) or "").strip()
            if not headlamp_secret or headlamp_secret.upper() == "CHANGEME":
                if set_nested(data, headlamp_path, _secrets.token_urlsafe(36)):
                    patched += 1
                generated_credentials.append(headlamp_path)

        credential_checks = {}
        if git_auth_mode == "ssh":
            private_key = str(get_nested(data, "opencenter.gitops.auth.ssh.private_key") or "").strip()
            public_key = str(get_nested(data, "opencenter.gitops.auth.ssh.public_key") or "").strip()
            credential_checks = {
                "auth_mode": "ssh",
                "private_key": private_key,
                "private_key_exists": _opencenter_lab_credential_exists(private_key),
                "public_key": public_key,
                "public_key_exists": _opencenter_lab_credential_exists(public_key),
            }
            if not credential_checks["private_key_exists"] or not credential_checks["public_key_exists"]:
                missing = []
                if not credential_checks["private_key_exists"]:
                    missing.append(private_key or "private key path")
                if not credential_checks["public_key_exists"]:
                    missing.append(public_key or "public key path")
                return jsonify({
                    "ok": False,
                    "error": "OpenCenter SSH credential is missing: " + ", ".join(missing),
                    "credential_checks": credential_checks,
                }), 400

        openstack_fields = fields if isinstance(fields, dict) else {}
        target_region = normalize_flex_region(
            str(
                openstack_fields.get("opencenter.infrastructure.cloud.openstack.region")
                or get_nested(data, "opencenter.infrastructure.cloud.openstack.region")
                or get_nested(data, "opencenter.meta.region")
                or ""
            ),
            str(
                openstack_fields.get("opencenter.infrastructure.cloud.openstack.auth_url")
                or get_nested(data, "opencenter.infrastructure.cloud.openstack.auth_url")
                or ""
            ),
        )
        if target_region:
            region_slug = target_region.lower()
            cluster_name = (
                get_nested(data, "opencenter.cluster.cluster_name")
                or get_nested(data, "opencenter.meta.name")
                or os.path.basename(cfg_path).replace("-config.yaml", "")
            )
            cluster_name = str(cluster_name or "my-cluster").strip() or "my-cluster"
            cluster_fqdn = f"{cluster_name}.{region_slug}.k8s.opencenter.cloud"
            derived_region_fields = {
                "opencenter.meta.region": target_region,
                "opencenter.cluster.cluster_fqdn": cluster_fqdn,
                "opencenter.infrastructure.node_naming.suffix": region_slug,
                "opencenter.infrastructure.networking.dns_zone_name": cluster_fqdn,
                "opencenter.infrastructure.networking.ntp_servers": [
                    f"time.{region_slug}.rackspace.com",
                    f"time2.{region_slug}.rackspace.com",
                ],
                "opencenter.infrastructure.cloud.openstack.region": target_region,
                "opencenter.infrastructure.cloud.openstack.auth_url": normalize_flex_auth_url(
                    str(get_nested(data, "opencenter.infrastructure.cloud.openstack.auth_url") or ""),
                    target_region,
                ),
                "opencenter.infrastructure.cloud.openstack.dns_zone_name": cluster_fqdn,
                "opencenter.infrastructure.cloud.openstack.networking.designate.dns_zone_name": cluster_fqdn,
                "opencenter.services.headlamp.hostname": f"dashboard.{cluster_fqdn}",
                "opencenter.services.keycloak.hostname": f"auth.{cluster_fqdn}",
                "opencenter.managed_services.alert-proxy.http_route_fqdn": f"alerts.{cluster_fqdn}",
                "secrets.global.aws.application.region": region_slug,
            }
            for dot_path, value in derived_region_fields.items():
                if set_nested(data, dot_path, value):
                    patched += 1

            # Some existing blueprints were initialized with legacy DFW-style
            # gp.5 flavor names. Flex IAD/SJC catalogs expose the same shapes as
            # gp.0, so translate only untouched gp.5 defaults for the selected
            # target region instead of letting deploy fail at Nova flavor lookup.
            if target_region in {"IAD3", "SJC3"}:
                for flavor_path in (
                    "opencenter.infrastructure.bastion.flavor",
                    "opencenter.infrastructure.compute.flavor_bastion",
                    "opencenter.infrastructure.compute.flavor_master",
                    "opencenter.infrastructure.compute.flavor_worker",
                    "opencenter.infrastructure.compute.flavor_worker_windows",
                ):
                    current_flavor = get_nested(data, flavor_path)
                    if isinstance(current_flavor, str) and current_flavor.startswith("gp.5."):
                        if set_nested(data, flavor_path, "gp.0." + current_flavor[len("gp.5."):]):
                            patched += 1

        service_names = {
            "monitoring": "kube-prometheus-stack",
            "kube-prometheus-stack": "kube-prometheus-stack",
        }
        for svc in disable_services:
            name = service_names.get(str(svc), str(svc))
            if name and set_nested(data, f"opencenter.services.{name}.enabled", False):
                patched += 1
        for svc in enable_services:
            name = service_names.get(str(svc), str(svc))
            if name and set_nested(data, f"opencenter.services.{name}.enabled", True):
                patched += 1

        temp_path = cfg_path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, sort_keys=False, default_flow_style=False)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, cfg_path)
        return jsonify({
            "ok": True,
            "patched": patched,
            "path": cfg_path,
            "git_auth_mode": git_auth_mode or None,
            "credential_checks": credential_checks,
            "generated_credentials": generated_credentials,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/api/openrc/read-config")
def read_config_file():
    """Return the text content of a config file for inline editing."""
    path = (request.args.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "no path"}), 400
    try:
        path = str(_opencenter_lab_resolve_path(path))
        if not os.path.exists(path):
            # Create empty file + dirs so the editor opens cleanly
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "a").close()
            return jsonify({"ok": True, "content": "", "created": True})
        if os.path.getsize(path) > 1024 * 1024:
            return jsonify({"ok": False, "error": "config exceeds the 1 MB lab editor limit"}), 413
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return jsonify({"ok": True, "content": f.read(1024 * 1024 + 1)})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/openrc/save-config")
def save_config_file():
    """Write edited content back to the config file."""
    body = request.get_json(force=True, silent=True) or {}
    path = (body.get("path") or "").strip()
    if not path:
        return jsonify({"ok": False, "error": "no path"}), 400
    try:
        path = str(_opencenter_lab_resolve_path(path))
        content = str(body.get("content", ""))
        if len(content.encode("utf-8")) > 1024 * 1024:
            return jsonify({"ok": False, "error": "config exceeds the 1 MB lab editor limit"}), 413
        if Path(path).suffix.lower() in {".yaml", ".yml"}:
            loaded = _yaml.safe_load(content) if content.strip() else {}
            if loaded is not None and not isinstance(loaded, dict):
                return jsonify({"ok": False, "error": "config root must be a YAML mapping"}), 400
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp_path = path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
        return jsonify({"ok": True, "bytes": len(content.encode("utf-8"))})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.post("/api/openrc/edit-config")
def edit_config_nano():
    """Shared labs use only the browser's bounded inline editor."""
    return jsonify(
        {
            "ok": False,
            "error": "Use the inline lab editor. Server-side terminal windows are disabled in shared training.",
        }
    ), 409


if __name__ == "__main__":
    # 5003 by default so this can run alongside the migration dashboard (5001).
    port = int(os.environ.get("AITRAIN_PORT", "5003"))
    host = os.environ.get("AITRAIN_HOST", "127.0.0.1")
    app.run(host=host, port=port, threaded=True, debug=False)
