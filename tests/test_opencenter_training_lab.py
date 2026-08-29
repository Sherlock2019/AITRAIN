#!/usr/bin/env python3
"""Concurrent dry run for the role-aware OpenCenter Quick Start sandbox."""

import csv
import io
import os
import shutil
import subprocess
import tempfile
import threading
import sys
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# app.py lives at the repository root, one level above tests/. Put that on the
# path explicitly so the suite runs from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LAB_ROOT = tempfile.mkdtemp(prefix="opencenter-five-user-dry-run-")
os.environ["OPENCENTER_TRAINING_LAB_ROOT"] = LAB_ROOT
os.environ["OPENCENTER_TRAINING_MAX_COMMANDS"] = "8"
os.environ["OPENCENTER_TRUST_SSO_HEADERS"] = "1"
os.environ["OPENCENTER_TRAINING_DEFAULT_COHORT"] = "Five User Dry Run"
os.environ["FLASK_SECRET_KEY"] = "test-only-opencenter-lab-secret"
os.environ["WORKFLOW_DASHBOARD_DISABLE_SELF_RESTART"] = "1"

from app import (  # noqa: E402
    app,
    _opencenter_inject_kubectl_timeout,
    _opencenter_lab_command_policy,
    _opencenter_lab_context,
    _opencenter_lab_credential_exists,
    _opencenter_lab_env,
)


class OpenCenterFiveUserDryRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(LAB_ROOT, ignore_errors=True)

    def exercise_user(self, number, role, barrier):
        client = app.test_client()
        self.assertEqual(client.get("/api/opencenter/lab-session").status_code, 401)

        name = f"{role} {number}"
        login = client.post(
            "/api/opencenter/training-login",
            json={"name": name, "role": role},
        )
        self.assertEqual(login.status_code, 200, login.get_data(as_text=True))
        self.assertEqual(login.get_json()["role"], role)

        info_response = client.get("/api/opencenter/lab-session")
        self.assertEqual(info_response.status_code, 200)
        info = info_response.get_json()
        self.assertEqual(info["learner"], name)
        self.assertEqual(info["role"], role)
        headers = {"X-OpenCenter-Lab-CSRF": info["csrf"]}
        org = info["suggested_org"]
        cluster = info["suggested_cluster"]
        unique_secret = f"five-user-secret-{number}"
        config_path = (
            f"$HOME/.config/opencenter/clusters/blueprints/"
            f"{org}/{cluster}/{cluster}-config.yaml"
        )

        saved = client.post(
            "/api/openrc/save-config",
            headers=headers,
            json={
                "path": config_path,
                "content": (
                    f"name: {cluster}\n"
                    f"learner: {number}\n"
                    f"password: {unique_secret}\n"
                ),
            },
        )
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))

        read_back = client.get(
            "/api/openrc/read-config",
            query_string={"path": config_path},
            headers=headers,
        )
        self.assertEqual(read_back.status_code, 200)
        self.assertIn(unique_secret, read_back.get_json()["content"])

        barrier.wait(timeout=15)
        command = client.post(
            "/api/stream/run-cmd",
            headers=headers,
            json={"command_id": "ocqs-cmd-pre-git", "cmd": "git --version"},
            buffered=True,
        )
        self.assertEqual(command.status_code, 200, command.get_data(as_text=True))
        command_text = command.get_data(as_text=True)
        self.assertIn("git version", command_text)
        self.assertIn("[EXIT 0]", command_text)

        published = client.post(
            "/api/opencenter/lab-result",
            headers=headers,
            json={
                "org": org,
                "cluster": cluster,
                "provider": "openstack",
                "completed_checks": number + 8,
                "role": "Instructor",
                "readiness": {"deployment_verified": number % 2 == 0},
            },
        )
        self.assertEqual(published.status_code, 200, published.get_data(as_text=True))
        self.assertEqual(published.get_json()["result"]["role"], role)

        feedback = client.post(
            "/api/opencenter/lab-feedback",
            headers=headers,
            json={
                "kind": "not_working" if number == 4 else "improvement",
                "stage": f"Stage {number + 1}",
                "message": f"Dry-run feedback from learner {number}.",
            },
        )
        self.assertEqual(feedback.status_code, 200, feedback.get_data(as_text=True))

        exported = client.get(
            "/api/opencenter/export-bundle",
            query_string={"org": org, "cluster": cluster},
            headers=headers,
        )
        self.assertEqual(exported.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(exported.data)) as bundle:
            combined = b"\n".join(bundle.read(name) for name in bundle.namelist())
        self.assertNotIn(unique_secret.encode(), combined)
        self.assertIn(b"REDACTED_FOR_TRAINING_EXPORT", combined)

        with client.session_transaction() as learner_session:
            home = (
                Path(LAB_ROOT)
                / learner_session["opencenter_lab_identity"]
                / learner_session["opencenter_lab_id"]
                / "home"
            )
        return {
            "client": client,
            "headers": headers,
            "info": info,
            "home": home,
            "config_path": config_path,
            "role": role,
        }

    def test_five_simultaneous_role_sessions_and_cohort_review(self):
        barrier = threading.Barrier(5)
        roles = ["Instructor", "Student", "Student", "Student", "Student"]
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [
                executor.submit(self.exercise_user, number, role, barrier)
                for number, role in enumerate(roles)
            ]
            users = [future.result(timeout=90) for future in futures]

        self.assertEqual(len({user["info"]["lab_id"] for user in users}), 5)
        self.assertEqual(len({str(user["home"]) for user in users}), 5)
        for user in users:
            self.assertTrue(user["home"].is_dir())

        other_config = (
            users[1]["home"]
            / ".config"
            / "opencenter"
            / "clusters"
            / "blueprints"
            / users[1]["info"]["suggested_org"]
            / users[1]["info"]["suggested_cluster"]
            / f"{users[1]['info']['suggested_cluster']}-config.yaml"
        )
        cross_read = users[0]["client"].get(
            "/api/openrc/read-config",
            query_string={"path": str(other_config)},
            headers=users[0]["headers"],
        )
        self.assertEqual(cross_read.status_code, 400)

        for user in users:
            review = user["client"].get(
                "/api/opencenter/cohort-review",
                headers=user["headers"],
            )
            self.assertEqual(review.status_code, 200)
            data = review.get_json()
            self.assertEqual(len(data["results"]), 5)
            self.assertEqual(len(data["feedback"]), 5)
            self.assertEqual(data["viewer_role"], user["role"])
            self.assertNotIn("five-user-secret", str(data))

        sso_override = users[1]["client"].get(
            "/api/opencenter/lab-session",
            headers={
                "X-Forwarded-User": "sso.instructor@example.com",
                "X-Auth-Request-Groups": "students,instructor",
                "X-Training-Cohort": "Five User Dry Run",
            },
        )
        self.assertEqual(sso_override.status_code, 200)
        self.assertTrue(sso_override.get_json()["sso_authenticated"])
        self.assertEqual(sso_override.get_json()["role"], "Instructor")
        self.assertEqual(sso_override.get_json()["learner"], "sso.instructor@example.com")


class OpenCenterCohortQandA(unittest.TestCase):
    """Q&A feedback: students ask, only instructors answer, everyone sees it."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def _session(self, name, role):
        client = app.test_client()
        client.post(
            "/api/opencenter/training-login", json={"name": name, "role": role}
        )
        token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
        return client, {"X-OpenCenter-Lab-CSRF": token}

    def _ask(self, client, headers, message):
        response = client.post(
            "/api/opencenter/lab-feedback",
            json={"kind": "question", "stage": "Stage 3", "message": message},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["feedback"]["id"]

    def test_question_kind_is_accepted_alongside_the_original_two(self):
        client, headers = self._session("Kind Check", "Student")
        for kind in ("improvement", "not_working", "question"):
            response = client.post(
                "/api/opencenter/lab-feedback",
                json={"kind": kind, "stage": "S", "message": "a valid message"},
                headers=headers,
            )
            self.assertEqual(response.status_code, 200, kind)
        rejected = client.post(
            "/api/opencenter/lab-feedback",
            json={"kind": "bogus", "stage": "S", "message": "a valid message"},
            headers=headers,
        )
        self.assertEqual(rejected.status_code, 400)

    def test_only_an_instructor_can_answer_a_question(self):
        student, student_headers = self._session("Asker", "Student")
        question_id = self._ask(student, student_headers, "How do I rotate the key?")

        self_answer = student.post(
            "/api/opencenter/lab-feedback-answer",
            json={"id": question_id, "answer": "guessing"},
            headers=student_headers,
        )
        self.assertEqual(self_answer.status_code, 403)

        instructor, instructor_headers = self._session("Coop", "Instructor")
        answered = instructor.post(
            "/api/opencenter/lab-feedback-answer",
            json={"id": question_id, "answer": "Run sops updatekeys."},
            headers=instructor_headers,
        )
        self.assertEqual(answered.status_code, 200, answered.get_data(as_text=True))
        self.assertEqual(answered.get_json()["feedback"]["answered_by"], "Coop")

    def test_answer_endpoint_validates_id_and_length_and_requires_csrf(self):
        instructor, headers = self._session("Validator", "Instructor")
        cases = [
            ({"id": "not-hex", "answer": "fine"}, 400),
            ({"id": "0" * 32, "answer": "fine"}, 404),
        ]
        for payload, expected in cases:
            response = instructor.post(
                "/api/opencenter/lab-feedback-answer", json=payload, headers=headers
            )
            self.assertEqual(response.status_code, expected, payload)

        student, student_headers = self._session("Short", "Student")
        question_id = self._ask(student, student_headers, "a real question here")
        too_short = instructor.post(
            "/api/opencenter/lab-feedback-answer",
            json={"id": question_id, "answer": "x"},
            headers=headers,
        )
        self.assertEqual(too_short.status_code, 400)

        # the new route must sit behind the same lab CSRF guard as the rest
        no_token = instructor.post(
            "/api/opencenter/lab-feedback-answer",
            json={"id": question_id, "answer": "no token supplied"},
        )
        self.assertEqual(no_token.status_code, 403)

    def test_instructor_review_shows_every_learner_and_the_posted_answers(self):
        asked = {}
        for name in ("Zain", "Rosa"):
            client, headers = self._session(name, "Student")
            asked[name] = self._ask(client, headers, f"{name} asks about SOPS")

        instructor, instructor_headers = self._session("Reviewer", "Instructor")
        for name, question_id in asked.items():
            self.assertEqual(
                instructor.post(
                    "/api/opencenter/lab-feedback-answer",
                    json={"id": question_id, "answer": f"Answer for {name}."},
                    headers=instructor_headers,
                ).status_code,
                200,
            )

        review = instructor.get(
            "/api/opencenter/cohort-review", headers=instructor_headers
        ).get_json()
        self.assertEqual(review["viewer_role"], "Instructor")
        by_id = {item["id"]: item for item in review["feedback"]}
        for name, question_id in asked.items():
            self.assertIn(question_id, by_id, f"{name}'s question is missing")
            self.assertEqual(by_id[question_id]["author"], name)
            self.assertEqual(by_id[question_id]["answer"], f"Answer for {name}.")

        # and the learner who asked can read the answer back
        student, student_headers = self._session("Zain", "Student")
        student_view = student.get(
            "/api/opencenter/cohort-review", headers=student_headers
        ).get_json()
        seen = {item["id"]: item for item in student_view["feedback"]}
        self.assertEqual(seen[asked["Zain"]]["answer"], "Answer for Zain.")


class OpenCenterTrainingLogExport(unittest.TestCase):
    """Training log rows and the CSV export learners hand to an instructor."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def _session(self, name, role):
        client = app.test_client()
        client.post(
            "/api/opencenter/training-login", json={"name": name, "role": role}
        )
        token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
        return client, {"X-OpenCenter-Lab-CSRF": token}, token

    def test_log_counts_results_feedback_and_open_questions(self):
        student, headers, _ = self._session("Logger", "Student")
        question = student.post(
            "/api/opencenter/lab-feedback",
            json={"kind": "question", "stage": "Stage 3", "message": "a real question"},
            headers=headers,
        ).get_json()["feedback"]["id"]
        student.post(
            "/api/opencenter/lab-result",
            json={"org": "acme", "cluster": "lab1", "completed_checks": 7},
            headers=headers,
        )

        log = student.get("/api/opencenter/training-log", headers=headers).get_json()
        self.assertTrue(log["ok"])
        self.assertGreaterEqual(log["counts"]["results"], 1)
        self.assertGreaterEqual(log["counts"]["questions"], 1)
        self.assertGreaterEqual(log["counts"]["unanswered"], 1)
        self.assertEqual(
            {row["record_type"] for row in log["rows"]}, {"result", "feedback"}
        )

        instructor, instructor_headers, _ = self._session("Marker", "Instructor")
        instructor.post(
            "/api/opencenter/lab-feedback-answer",
            json={"id": question, "answer": "Answered for the log."},
            headers=instructor_headers,
        )
        # Other tests in this module share the cohort store, so assert on this
        # question rather than the cohort-wide unanswered count.
        after = instructor.get(
            "/api/opencenter/training-log", headers=instructor_headers
        ).get_json()
        answered = [
            row
            for row in after["rows"]
            if row.get("answer") == "Answered for the log."
        ]
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0]["answered_by"], "Marker")
        self.assertLess(after["counts"]["unanswered"], log["counts"]["unanswered"])

    def test_csv_export_neutralizes_formulas_and_redacts_credentials(self):
        student, headers, token = self._session("Exporter", "Student")
        student.post(
            "/api/opencenter/lab-feedback",
            json={
                "kind": "not_working",
                "stage": "Stage 3",
                "message": "=cmd|calc!A1 and password: hunter2 plus token=abcd1234",
            },
            headers=headers,
        )

        response = student.get(f"/api/opencenter/training-log.csv?lab_token={token}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.headers["Content-Type"])
        self.assertIn("attachment", response.headers["Content-Disposition"])

        body = response.get_data(as_text=True)
        cells = [
            cell
            for row in csv.reader(io.StringIO(body))
            for cell in row
            if "cmd|calc" in cell
        ]
        self.assertTrue(cells, "the message should appear in the export")
        self.assertTrue(
            cells[0].startswith("'="),
            f"spreadsheet formula was not neutralized: {cells[0]!r}",
        )
        self.assertNotIn("hunter2", body)
        self.assertNotIn("abcd1234", body)
        self.assertIn("[REDACTED]", body)

    def test_both_log_routes_require_the_lab_token(self):
        anonymous = app.test_client()
        self.assertIn(
            anonymous.get("/api/opencenter/training-log").status_code, (401, 403)
        )
        student, headers, _ = self._session("Guarded", "Student")
        self.assertEqual(
            student.get("/api/opencenter/training-log.csv").status_code, 403
        )


class OpenCenterCommandPolicyDirectoryTraversal(unittest.TestCase):
    """The one documented "cd .." idiom must pass; everything else with ".."
    must still be blocked, since the lab isolates learners by directory
    under _OPENCENTER_LAB_BASE rather than by OS user or chroot."""

    RECOMMENDED_INSTALL = (
        "export GIT_TERMINAL_PROMPT=0 MISE_YES=1\n"
        "if [ -x openCenter-cli/bin/opencenter ]; then\n"
        '  echo "OpenCenter CLI already built - skipping clone and build"\n'
        "else\n"
        "  [ -d openCenter-cli/.git ] || git clone --depth 1 "
        "https://github.com/opencenter-cloud/openCenter-cli.git\n"
        "  cd openCenter-cli\n"
        "  mise trust\n"
        "  mise install\n"
        "  mise run build\n"
        "  cd ..\n"
        "fi\n\n"
        "./openCenter-cli/bin/opencenter version"
    )

    def test_the_actual_recommended_install_command_is_allowed(self):
        allowed, reason = _opencenter_lab_command_policy(
            "ocqs-cmd-1rec", self.RECOMMENDED_INSTALL
        )
        self.assertTrue(allowed, reason)

    def test_bare_cd_up_does_not_trip_the_traversal_check(self):
        # A bare "cd .." has no curriculum marker (git/opencenter/etc.) of its
        # own, so it is correctly rejected by that later, unrelated check -
        # this test isolates the traversal check specifically by confirming
        # that rejection reason, not the marker one, is what does NOT fire.
        allowed, reason = _opencenter_lab_command_policy("ocqs-cmd-x", "cd ..")
        self.assertFalse(allowed)
        self.assertNotIn("traversal", reason)
        self.assertIn("curriculum", reason)

    def test_cd_up_as_only_statement_in_a_chain_is_allowed(self):
        allowed, _ = _opencenter_lab_command_policy(
            "ocqs-cmd-x", "cd openCenter-cli && mise run build; cd ..; echo done"
        )
        self.assertTrue(allowed)

    def test_chained_cd_up_twice_is_still_blocked(self):
        allowed, reason = _opencenter_lab_command_policy(
            "ocqs-cmd-x", "cd ..;cd .."
        )
        self.assertFalse(allowed)
        self.assertIn("traversal", reason)

    def test_cd_up_into_a_named_path_is_still_blocked(self):
        allowed, _ = _opencenter_lab_command_policy("ocqs-cmd-x", "cd ../foo")
        self.assertFalse(allowed)

    def test_dotdot_embedded_in_another_path_is_still_blocked(self):
        allowed, _ = _opencenter_lab_command_policy(
            "ocqs-cmd-x", "cat ../../secrets/token"
        )
        self.assertFalse(allowed)

    def test_dotdot_after_a_safe_cd_up_is_still_blocked(self):
        allowed, _ = _opencenter_lab_command_policy(
            "ocqs-cmd-x", "cd ..; cat ../secrets"
        )
        self.assertFalse(allowed)


class OpenCenterKubectlTimeoutInjection(unittest.TestCase):
    """kubectl get against an undeployed/unreachable cluster must fail fast
    instead of retrying client-go's backoff for minutes."""

    def test_simple_get_gains_the_flag(self):
        self.assertEqual(
            _opencenter_inject_kubectl_timeout("kubectl get nodes"),
            "kubectl get --request-timeout=15s nodes",
        )

    def test_flag_lands_before_a_trailing_pipe_not_after(self):
        out = _opencenter_inject_kubectl_timeout(
            "kubectl get pods -A -o wide 2>&1 | head -30"
        )
        self.assertEqual(
            out, "kubectl get --request-timeout=15s pods -A -o wide 2>&1 | head -30"
        )
        self.assertNotIn("head -30 --request-timeout", out)

    def test_multiple_invocations_in_one_multiline_command_all_get_it(self):
        cmd = (
            "kubectl get nodes\n"
            "kubectl get kustomizations -n flux-system\n"
            "kubectl get helmreleases -A"
        )
        out = _opencenter_inject_kubectl_timeout(cmd)
        self.assertEqual(out.count("--request-timeout=15s"), 3)

    def test_idempotent_when_flag_already_present(self):
        cmd = "kubectl get nodes --request-timeout=30s"
        self.assertEqual(_opencenter_inject_kubectl_timeout(cmd), cmd)

    def test_non_get_kubectl_subcommands_are_untouched(self):
        cmd = "kubectl describe node my-node\nkubectl logs my-pod"
        self.assertEqual(_opencenter_inject_kubectl_timeout(cmd), cmd)

    def test_non_kubectl_commands_are_untouched(self):
        cmd = "opencenter cluster validate myorg/mycluster"
        self.assertEqual(_opencenter_inject_kubectl_timeout(cmd), cmd)

    def test_the_actual_transcript_command_gets_all_three_flags(self):
        cmd = (
            "export KUBECONFIG=$HOME/.config/opencenter/clusters/gitops/"
            "demoorg/infrastructure/clusters/cluster1/kubeconfig.yaml\n"
            "kubectl get nodes\n"
            "kubectl get kustomizations -n flux-system\n"
            "kubectl get helmreleases -A"
        )
        out = _opencenter_inject_kubectl_timeout(cmd)
        self.assertEqual(out.count("--request-timeout=15s"), 3)
        self.assertIn("export KUBECONFIG=", out)


class OpenCenterSshCredentialPathResolution(unittest.TestCase):
    """A real bug from a live run: cluster init generates the SSH keypair at
    exactly the path the UI shows and defaults GitOps SSH auth to, but the
    existence check used os.path.expanduser - which only handles a leading
    "~" and leaves the literal string "$HOME" untouched - so the check always
    reported the key missing even when cluster init had already created it."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def test_home_templated_path_resolves_to_a_real_generated_key(self):
        with app.test_client() as client:
            client.post(
                "/api/opencenter/training-login",
                json={"name": "CredCheck", "role": "Student"},
            )
            token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
            headers = {"X-OpenCenter-Lab-CSRF": token}
            context = _opencenter_lab_context(create=False)
            home = context["home"]

            org, cluster = "credorg", "credcluster"
            ssh_dir = home / ".config" / "opencenter" / "clusters" / "secrets" / org / cluster / "ssh"
            ssh_dir.mkdir(parents=True, exist_ok=True)
            (ssh_dir / cluster).write_text("fake-private-key\n", encoding="utf-8")
            (ssh_dir / f"{cluster}.pub").write_text("fake-public-key\n", encoding="utf-8")

            private_ui_path = f"$HOME/.config/opencenter/clusters/secrets/{org}/{cluster}/ssh/{cluster}"
            public_ui_path = private_ui_path + ".pub"

            # Same helper the endpoint uses - exercised directly, not just via HTTP.
            self.assertTrue(_opencenter_lab_credential_exists(private_ui_path))
            self.assertTrue(_opencenter_lab_credential_exists(public_ui_path))

            cfg_path = f"$HOME/.config/opencenter/clusters/blueprints/{org}/{cluster}/{cluster}-config.yaml"
            response = client.post(
                "/api/openrc/patch-config",
                json={
                    "path": cfg_path,
                    "git_auth_mode": "ssh",
                    "fields": {
                        "opencenter.gitops.repository.url": "ssh://git@github.com/x/y.git",
                        "opencenter.gitops.auth.ssh.private_key": private_ui_path,
                        "opencenter.gitops.auth.ssh.public_key": public_ui_path,
                    },
                },
                headers=headers,
            )
            payload = response.get_json()
            self.assertEqual(response.status_code, 200, payload)
            self.assertTrue(payload["ok"], payload)
            self.assertTrue(payload["credential_checks"]["private_key_exists"])
            self.assertTrue(payload["credential_checks"]["public_key_exists"])

    def test_a_genuinely_missing_key_is_still_correctly_reported_missing(self):
        with app.test_client() as client:
            client.post(
                "/api/opencenter/training-login",
                json={"name": "CredCheckMissing", "role": "Student"},
            )
            token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
            headers = {"X-OpenCenter-Lab-CSRF": token}
            missing_path = (
                "$HOME/.config/opencenter/clusters/secrets/"
                "neverinit/nocluster/ssh/nocluster"
            )
            response = client.post(
                "/api/openrc/patch-config",
                json={
                    "path": "$HOME/.config/opencenter/clusters/blueprints/"
                    "neverinit/nocluster/nocluster-config.yaml",
                    "git_auth_mode": "ssh",
                    "fields": {
                        "opencenter.gitops.repository.url": "ssh://git@github.com/x/y.git",
                        "opencenter.gitops.auth.ssh.private_key": missing_path,
                        "opencenter.gitops.auth.ssh.public_key": missing_path + ".pub",
                    },
                },
                headers=headers,
            )
            payload = response.get_json()
            self.assertEqual(response.status_code, 400)
            self.assertFalse(payload["ok"])
            self.assertIn("SSH credential is missing", payload["error"])
            self.assertFalse(payload["credential_checks"]["private_key_exists"])
            self.assertFalse(payload["credential_checks"]["public_key_exists"])

    def test_empty_input_is_false_without_needing_a_session(self):
        # Short-circuits before touching the lab session at all.
        self.assertFalse(_opencenter_lab_credential_exists(""))

    def test_path_escaping_input_is_false_not_a_crash(self):
        with app.test_client() as client:
            client.post(
                "/api/opencenter/training-login",
                json={"name": "CredCheckEscape", "role": "Student"},
            )
            client.get("/api/opencenter/lab-session")
            self.assertFalse(
                _opencenter_lab_credential_exists("../../../../etc/passwd")
            )


class OpenCenterOwnGitOpsRepoCommandPolicy(unittest.TestCase):
    """gh (GitHub CLI) commands for the "create your own GitOps repo" flow -
    device-flow auth, repo creation, deploy-key registration - must be
    allowed, while the policy's other safety checks still apply to them."""

    def test_the_actual_commands_this_feature_sends_are_all_allowed(self):
        commands = [
            "gh auth login --hostname github.com --git-protocol ssh --web",
            "gh auth status --hostname github.com",
            'gh repo create alice-opencenter-gitops --private --description "OpenCenter GitOps repo"'
            ' || echo "[INFO] repo may already exist, continuing"',
            "GH_OWNER=$(gh api user --jq .login)",
            "gh repo deploy-key add $HOME/.config/opencenter/clusters/secrets/"
            "alice-org/alice-cluster1/ssh/alice-cluster1.pub --repo \"$GH_OWNER/"
            'alice-opencenter-gitops" --title "alice-opencenter-gitops-deploy-key" --allow-write'
            ' || echo "[INFO] deploy key may already be registered"',
            "echo REPO_URL=ssh://git@github.com/$GH_OWNER/alice-opencenter-gitops.git",
        ]
        for cmd in commands:
            allowed, reason = _opencenter_lab_command_policy("ocqs-cmd-owngitops-create", cmd)
            self.assertTrue(allowed, f"{reason}: {cmd!r}")

    def test_gh_does_not_open_a_backdoor_around_other_safety_checks(self):
        cases = [
            "gh auth login --web; sudo rm -rf /",
            "gh repo create x --private && cat /etc/shadow",
            "gh repo create x; cd ..; cd ..",
        ]
        for cmd in cases:
            allowed, _ = _opencenter_lab_command_policy("ocqs-cmd-x", cmd)
            self.assertFalse(allowed, cmd)


class OpenCenterLearnerBuiltCliOnPath(unittest.TestCase):
    """Stage 1 builds the CLI to ~/openCenter-cli/bin/opencenter and never
    installs it onto PATH. Bare `opencenter ...` in later stages therefore
    only worked on hosts that happened to have a pre-installed copy at
    ~/.local/bin/opencenter - true on the dev box, false on a fresh hosted
    deployment, where every stage failed with "command not found"."""

    def test_learner_build_dir_is_on_path(self):
        home = Path(tempfile.mkdtemp())
        env = _opencenter_lab_env(home)
        self.assertIn(str(home / "openCenter-cli" / "bin"), env["PATH"])

    def test_learner_build_precedes_the_shared_server_copy(self):
        # A student's own freshly-built CLI should win over a stale shared one.
        home = Path(tempfile.mkdtemp())
        paths = _opencenter_lab_env(home)["PATH"].split(os.pathsep)
        learner = paths.index(str(home / "openCenter-cli" / "bin"))
        shared = [
            i for i, p in enumerate(paths)
            if p.endswith("/.local/bin") and str(home) not in p
        ]
        if shared:
            self.assertLess(learner, shared[0])

    def test_bare_opencenter_resolves_with_no_preinstalled_copy(self):
        """The actual hosted-deployment failure case, end to end."""
        home = Path(tempfile.mkdtemp())
        cli_bin = home / "openCenter-cli" / "bin"
        cli_bin.mkdir(parents=True)
        built = cli_bin / "opencenter"
        built.write_text('#!/bin/sh\necho "opencenter version: student-build"\n')
        built.chmod(0o755)

        # Strip every path except the learner's own, simulating a host where
        # no shared /home/<user>/.local/bin/opencenter was ever provisioned.
        hosted_path = os.pathsep.join(
            [str(home / ".local" / "bin"), str(cli_bin), "/usr/bin", "/bin"]
        )
        env = dict(_opencenter_lab_env(home), PATH=hosted_path)
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-lc", "opencenter version"],
            env=env, cwd=str(home), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("student-build", result.stdout)


class OpenCenterExportBundleCarriesNoCredentials(unittest.TestCase):
    """The bundle labels itself credentials_included: false, so that has to be
    true for every file shape, not just YAML. Before this was fixed only
    .yaml/.yml went through the scrubber and everything else - a .txt holding
    OS_PASSWORD=, a generated id_ed25519, a PEM under a .bin name - was written
    into the zip verbatim under a header asserting it was safe to share."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def test_keys_are_dropped_and_secrets_redacted_in_every_file_shape(self):
        with app.test_client() as client:
            client.post(
                "/api/opencenter/training-login",
                json={"name": "Exporter", "role": "Student"},
            )
            token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
            home = _opencenter_lab_context(create=False)["home"]

            org, cluster = "exportorg", "exportcluster"
            blueprint = (
                home / ".config" / "opencenter" / "clusters" / "blueprints" / org / cluster
            )
            blueprint.mkdir(parents=True, exist_ok=True)
            (blueprint / f"{cluster}-config.yaml").write_text(
                "opencenter:\n  gitops:\n    auth:\n      token: ghp_REALTOKENVALUE\n",
                encoding="utf-8",
            )
            # Non-YAML text, both assignment shapes.
            (blueprint / "notes.txt").write_text(
                "OS_PASSWORD=SuperSecret123\napi_key: abcdef123456\n", encoding="utf-8"
            )
            # A key by name, and a key hiding behind an innocuous extension.
            (blueprint / "id_ed25519").write_text(
                "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaA\n", encoding="utf-8"
            )
            (blueprint / "stray.bin").write_bytes(
                b"-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n"
            )
            (blueprint / "harmless.txt").write_text("cluster notes\n", encoding="utf-8")

            response = client.get(
                f"/api/opencenter/export-bundle?org={org}&cluster={cluster}"
                f"&lab_token={token}"
            )
            self.assertEqual(response.status_code, 200)

            bundle = zipfile.ZipFile(io.BytesIO(response.data))
            names = bundle.namelist()
            blob = b"".join(bundle.read(name) for name in names)

            for secret in (
                b"ghp_REALTOKENVALUE",
                b"SuperSecret123",
                b"abcdef123456",
                b"BEGIN OPENSSH PRIVATE KEY",
                b"BEGIN RSA PRIVATE KEY",
            ):
                self.assertNotIn(secret, blob, f"{secret!r} left the lab in the bundle")

            # Key-shaped files are dropped outright, not merely redacted.
            self.assertFalse([n for n in names if n.endswith(("id_ed25519", "stray.bin"))])
            # ...and the export is still useful for everything else.
            self.assertTrue([n for n in names if n.endswith("harmless.txt")])
            self.assertIn(b"cluster notes", blob)


class OpenCenterCliDeepDiveBands(unittest.TestCase):
    """The two CLI bands (ocdd-, ocda-) are gated by the same command-id
    allowlist as every other band. A new band whose prefix is not in that
    pattern renders fine and then has every Run button rejected, which is a
    failure mode that only shows up when somebody clicks one."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def test_the_cli_band_prefixes_are_accepted(self):
        for command_id in (
            "ocdd-cmd-build", "ocda-cmd-pool", "ocdd-cmd-cat-17", "ocpl-cmd-init",
        ):
            ok, why = _opencenter_lab_command_policy(
                command_id, "opencenter cluster list"
            )
            self.assertTrue(ok, f"{command_id} rejected: {why}")

    def test_an_unregistered_prefix_is_still_rejected(self):
        ok, _ = _opencenter_lab_command_policy(
            "ocXX-cmd-anything", "opencenter cluster list"
        )
        self.assertFalse(ok)

    def test_the_deep_dive_toolchain_is_in_the_curriculum(self):
        for command in (
            "go build -o bin/opencenter ./cmd/opencenter",
            "go test ./...",
            "gofmt -l .",
            "bin/bench run full --environment emulated",
        ):
            ok, why = _opencenter_lab_command_policy("ocdd-cmd-x", command)
            self.assertTrue(ok, f"{command!r} rejected: {why}")

    def test_the_go_wildcard_carve_out_does_not_open_traversal(self):
        # "./..." is stripped before the ".." check so `go test ./...` works.
        # Nothing with a real parent segment may ride in on that exception.
        for command in (
            "go test ../...",
            "go test ../../other-learner/...",
            "go test ./... ; cd ../../elsewhere",
            "opencenter cluster list ../../..",
            "cp ../../other/kubeconfig .",
        ):
            ok, why = _opencenter_lab_command_policy("ocdd-cmd-x", command)
            self.assertFalse(ok, f"{command!r} was allowed")
            self.assertIn("traversal", why)

    def test_the_single_cd_dotdot_idiom_still_works(self):
        ok, why = _opencenter_lab_command_policy(
            "ocdd-cmd-x", "go build ./cmd/opencenter; cd .."
        )
        self.assertTrue(ok, why)

    def test_a_bare_go_word_does_not_open_the_allowlist(self):
        # "go " as a marker would match any command containing the word, which
        # is not an allowlist. Only the named subcommands are in curriculum.
        ok, _ = _opencenter_lab_command_policy("ocdd-cmd-x", "mongod --version")
        self.assertFalse(ok)


class OpenCenterKindIsTheDefaultTarget(unittest.TestCase):
    """Every band targets kind unless the learner asks for otherwise: it needs
    only Docker, costs nothing and creates no cloud resources, so a lab can be
    finished without credentials. A result posted with no provider used to be
    recorded as openstack, which mislabels the whole cohort's training log."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def _client(self):
        client = app.test_client()
        client.post(
            "/api/opencenter/training-login",
            json={"name": "Kind Default", "role": "Student"},
        )
        token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
        return client, {"X-OpenCenter-Lab-CSRF": token}

    def test_a_result_with_no_provider_is_recorded_as_kind(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-result",
            json={"org": "kindorg", "cluster": "kindcluster"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["result"]["provider"], "kind")

    def test_an_unrecognised_provider_falls_back_to_kind(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-result",
            json={"org": "kindorg", "cluster": "kindcluster", "provider": "azure"},
            headers=headers,
        )
        self.assertEqual(response.get_json()["result"]["provider"], "kind")

    def test_openstack_is_still_available_when_asked_for(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-result",
            json={"org": "kindorg", "cluster": "kindcluster", "provider": "openstack"},
            headers=headers,
        )
        self.assertEqual(response.get_json()["result"]["provider"], "openstack")


class OpenCenterCliCatalogEndpoint(unittest.TestCase):
    """The catalogue is read from the test bench's commands.json, which carries
    the absolute path of whoever generated it. That is host layout disclosure
    and no part of the lab needs it."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def test_the_catalogue_never_serves_the_generating_host_path(self):
        with app.test_client() as client:
            response = client.get("/api/opencenter/cli-catalog")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertTrue(payload["ok"])
            raw = response.get_data(as_text=True)
            self.assertNotIn('"binary"', raw)
            self.assertNotIn("/home/", raw)
            self.assertNotIn("/Users/", raw)

    def test_a_missing_catalogue_is_reported_rather_than_erroring(self):
        # The band shows a setup card when the bench is not installed; that
        # depends on a 200 with configured:false, not on a 404 or a 500.
        previous = os.environ.get("OPENCENTER_CLI_CATALOG")
        os.environ["OPENCENTER_CLI_CATALOG"] = "/nonexistent/commands.json"
        try:
            import app as app_module

            app_module._CLI_CATALOG_CACHE.update(
                {"path": None, "mtime": None, "data": None}
            )
            # Only meaningful when no sibling checkout satisfies the fallback.
            if app_module._cli_catalog_path() is None:
                with app.test_client() as client:
                    payload = client.get("/api/opencenter/cli-catalog").get_json()
                    self.assertTrue(payload["ok"])
                    self.assertFalse(payload["configured"])
                    self.assertIn("hint", payload)
        finally:
            if previous is None:
                os.environ.pop("OPENCENTER_CLI_CATALOG", None)
            else:
                os.environ["OPENCENTER_CLI_CATALOG"] = previous
            import app as app_module

            app_module._CLI_CATALOG_CACHE.update(
                {"path": None, "mtime": None, "data": None}
            )


class OpenCenterCliDefectFiling(unittest.TestCase):
    """A learner's defect report carries the test bench's Finding shape so it
    merges with report.json. That only holds if the fields are actually
    validated - a free-text category makes the two incomparable again."""

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=True)

    def _client(self):
        client = app.test_client()
        client.post(
            "/api/opencenter/training-login",
            json={"name": "Defect Filer", "role": "Student"},
        )
        token = client.get("/api/opencenter/lab-session").get_json()["csrf"]
        return client, {"X-OpenCenter-Lab-CSRF": token}

    def _defect(self, **overrides):
        body = {
            "kind": "cli_defect",
            "message": "backup list --output json exits 0 while printing prose.",
            "command": "opencenter cluster backup list --output json",
            "environment": "emulated",
            "expected": "Machine-readable JSON on stdout.",
            "actual": "Exit 0 and an English sentence.",
            "category": "Product defect",
            "cli_version": "0.0.1-b1907da",
        }
        body.update(overrides)
        return body

    def test_a_complete_defect_is_accepted_and_keeps_its_finding_fields(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-feedback", json=self._defect(), headers=headers
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        item = response.get_json()["feedback"]
        self.assertEqual(item["kind"], "cli_defect")
        self.assertEqual(item["category"], "Product defect")
        self.assertEqual(item["environment"], "emulated")
        self.assertIn("backup list", item["command"])
        self.assertFalse(item["regression"])

    def test_a_defect_without_expected_and_actual_is_refused(self):
        client, headers = self._client()
        for missing in ("expected", "actual", "command"):
            response = client.post(
                "/api/opencenter/lab-feedback",
                json=self._defect(**{missing: ""}),
                headers=headers,
            )
            self.assertEqual(response.status_code, 400, f"{missing} was not required")

    def test_the_classification_is_a_closed_set(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-feedback",
            json=self._defect(category="Someone else's problem"),
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)

    def test_the_environment_is_a_closed_set(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-feedback",
            json=self._defect(environment="production-ish"),
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)

    def test_credentials_pasted_into_a_defect_are_redacted_on_the_way_in(self):
        client, headers = self._client()
        response = client.post(
            "/api/opencenter/lab-feedback",
            json=self._defect(
                actual="failed with OS_PASSWORD=hunter2 and token: ghp_REALTOKEN",
            ),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        stored = response.get_json()["feedback"]["actual"]
        self.assertNotIn("hunter2", stored)
        self.assertNotIn("ghp_REALTOKEN", stored)
        self.assertIn("[REDACTED]", stored)

    def test_a_filed_defect_reaches_the_training_log_export(self):
        client, headers = self._client()
        client.post(
            "/api/opencenter/lab-feedback",
            json=self._defect(reproduce="bin/bench run full --environment emulated"),
            headers=headers,
        )
        csv_text = client.get(
            "/api/opencenter/training-log.csv", headers=headers
        ).get_data(as_text=True)
        self.assertIn("cli_defect", csv_text)
        self.assertIn("Product defect", csv_text)
        self.assertIn("bin/bench run full", csv_text)
        # The Finding columns must exist in the header, not just the values.
        for column in ("command", "expected", "actual", "category", "reproduce"):
            self.assertIn(column, csv_text.splitlines()[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
