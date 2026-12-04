import json
import os
import subprocess
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .security import validate_production_settings

from .ai_engine.agent_runner import (
    classify_command_safety,
    parse_agent_response,
    run_agent_turn,
    validate_agent_git_args,
)
from .ai_engine.gemini_client import GeminiClient, validate_model_id
from .ai_engine.prompts import get_system_prompt
from .git_engine.diff import parse_diff_output
from .git_engine.secrets import redact_match, scan_diff_content, scan_file_content
from .models import AgentApproval, AuditLog, BlameConfig, UserRepositoryAccess


def _grant_manage_settings(user: User) -> User:
    from django.contrib.auth.models import Permission
    perm = Permission.objects.get(codename="manage_settings", content_type__app_label="blame_app")
    user.user_permissions.add(perm)
    return user


def _create_operator(
    username: str,
    password: str = "Str0ng!Pass#2026",
    is_staff: bool = True,
    can_manage_settings: bool = False,
) -> User:
    user = User.objects.create_user(username=username, password=password, is_staff=is_staff)
    if can_manage_settings:
        _grant_manage_settings(user)
    return user


class GitEngineTests(TestCase):
    def test_secret_scanner(self):
        sample_diff = (
            "diff --git a/config.py b/config.py\n"
            "--- a/config.py\n"
            "+++ b/config.py\n"
            "@@ -1,3 +1,4 @@\n"
            '+AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n'
            '+GOOGLE_KEY = "AIza' + "B" * 35 + '"\n'
            '+GITHUB_PAT = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"\n'
        )
        findings = scan_diff_content(sample_diff)
        self.assertGreaterEqual(len(findings), 3)
        rules = [f.rule_name for f in findings]
        self.assertIn("AWS Access Key ID", rules)
        self.assertIn("Google API Key", rules)
        self.assertIn("GitHub Personal Access Token", rules)

    def test_secret_redaction(self):
        self.assertEqual(redact_match("AKIAIOSFODNN7EXAMPLE"), "AKIA****")
        self.assertEqual(redact_match("abc"), "****")

    def test_diff_parser(self):
        sample_diff = """diff --git a/test.txt b/test.txt
index 0000000..e69de29
--- a/test.txt
+++ b/test.txt
@@ -0,0 +1,2 @@
+hello
+world
"""
        diffs = parse_diff_output(sample_diff)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].path, "test.txt")
        self.assertEqual(diffs[0].additions, 2)
        self.assertEqual(len(diffs[0].hunks), 1)

    def test_agent_safety_classification(self):
        self.assertEqual(classify_command_safety(["status"]), "SAFE")
        self.assertEqual(classify_command_safety(["log", "--oneline"]), "SAFE")
        self.assertEqual(classify_command_safety(["log", "--grep=--hard"]), "SAFE")
        self.assertEqual(classify_command_safety(["diff"]), "SAFE")
        self.assertEqual(classify_command_safety(["branch", "-a"]), "SAFE")
        self.assertEqual(classify_command_safety(["remote", "-v"]), "SAFE")
        self.assertEqual(classify_command_safety(["add", "-A"]), "CAUTION")
        self.assertEqual(classify_command_safety(["checkout", "-b", "new-feature"]), "CAUTION")
        self.assertEqual(classify_command_safety(["commit", "-m", "msg"]), "COMMIT_APPROVAL_REQUIRED")
        self.assertEqual(classify_command_safety(["reset", "--hard", "HEAD~1"]), "DESTRUCTIVE")
        self.assertEqual(classify_command_safety(["push", "--force"]), "DESTRUCTIVE")
        self.assertEqual(classify_command_safety(["clean", "-fd"]), "DESTRUCTIVE")
        self.assertEqual(classify_command_safety(["clean", "-d", "-f"]), "DESTRUCTIVE")

    def test_agent_response_parsing(self):
        sample_llm_response = """I will inspect the repository first.
[TOOL_USE] git status
[TOOL_USE] git log -n 1
Then I will report back."""
        plan = parse_agent_response(sample_llm_response)
        self.assertEqual(len(plan.steps), 2)
        self.assertEqual(plan.steps[0].command, "git status")
        self.assertEqual(plan.steps[1].command, "git log -n 1")

    def test_system_prompts(self):
        self.assertIn("conventional commit", get_system_prompt("commit"))
        self.assertIn("Git mentor", get_system_prompt("explain"))
        self.assertIn("[TOOL_USE]", get_system_prompt("agent"))


class ViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = _create_operator("operator1", can_manage_settings=True)
        self.client.force_login(self.user)

    def test_all_views_render(self):
        views_to_test = [
            "blame:dashboard",
            "blame:staging",
            "blame:commit",
            "blame:branches",
            "blame:timeline",
            "blame:time_travel",
            "blame:reflog",
            "blame:stash",
            "blame:merge_resolve",
            "blame:bisect",
            "blame:cherry_pick",
            "blame:workflow_builder",
            "blame:github",
            "blame:ai_mentor",
            "blame:ai_code_mentor",
            "blame:agent",
            "blame:settings",
        ]
        for v in views_to_test:
            resp = self.client.get(reverse(v))
            self.assertEqual(resp.status_code, 200, f"View {v} failed with status {resp.status_code}")

    def test_custom_gemini_model_settings(self):
        post_data = {
            "gemini_api_key": "AIzaTestKey1234567890",
            "gemini_model": "custom",
            "custom_gemini_model": "gemini-2.0-flash-thinking-exp",
            "confirm_destructive": "on",
            "auto_scan_secrets": "on",
            "secrets_allowlist": "",
            "active_repo_path": "",
        }
        resp = self.client.post(reverse("blame:settings"), post_data)
        self.assertEqual(resp.status_code, 302)

        config = BlameConfig.get_solo()
        self.assertEqual(config.gemini_model, "gemini-2.0-flash-thinking-exp")
        self.assertEqual(self.client.session.get("gemini_model"), "gemini-2.0-flash-thinking-exp")

        get_resp = self.client.get(reverse("blame:settings"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertTrue(get_resp.context["is_custom_model"])

    def test_api_test_ai_endpoint(self):
        payload = json.dumps({"api_key": "", "model": "gemini-exp-1206"})
        resp = self.client.post(reverse("blame:api_test_ai"), payload, content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["success"])
        self.assertIn("No Gemini API key configured", data["error"])

    def test_commit_requires_user_approval_in_agent(self):
        safety = classify_command_safety(["commit", "-m", "feat: update"])
        self.assertEqual(safety, "COMMIT_APPROVAL_REQUIRED")

        plan = parse_agent_response('[TOOL_USE] git commit -m "feat: user flow"')
        self.assertEqual(len(plan.steps), 1)
        self.assertTrue(plan.steps[0].requires_approval)
        self.assertEqual(plan.steps[0].safety_level, "COMMIT_APPROVAL_REQUIRED")

    def test_staging_view_empty_right_box_until_file_selected(self):
        resp = self.client.get(reverse("blame:staging"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_file"], "")
        self.assertEqual(len(resp.context["file_diffs"]), 0)
        self.assertContains(resp, "No File Selected")

    def test_ai_code_mentor_studio_view(self):
        resp = self.client.get(reverse("blame:ai_code_mentor"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("file_path", resp.context)
        self.assertContains(resp, "AI Mentor Code Studio")
        self.assertContains(resp, "Suggested Code")


class SecurityRegressionTests(TestCase):
    """Comprehensive regression suite covering Pentest & Exposure Report findings F-01 through F-09."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_dir = os.path.join(self.temp_dir.name, "ws")
        self.workspace_sibling_dir = os.path.join(self.temp_dir.name, "ws_evil")
        self.outside_dir = os.path.join(self.temp_dir.name, "outside_repo")

        self.repo_dir = os.path.join(self.workspace_dir, "repo")
        self.repo_two_dir = os.path.join(self.workspace_dir, "repo_two")
        self.sibling_repo_dir = os.path.join(self.workspace_dir, "repo_evil")

        for d in (
            self.repo_dir,
            self.repo_two_dir,
            self.sibling_repo_dir,
            self.workspace_sibling_dir,
            self.outside_dir,
        ):
            os.makedirs(d, exist_ok=True)
            subprocess.run(["git", "init"], cwd=d, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=d, check=True)
            subprocess.run(["git", "config", "user.name", "Test Operator"], cwd=d, check=True)
            with open(os.path.join(d, "hello.py"), "w", encoding="utf-8") as f:
                f.write("print('initial')\n")
            subprocess.run(["git", "add", "hello.py"], cwd=d, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=d, check=True, capture_output=True)

        self.operator_a = _create_operator("op_a", can_manage_settings=True)
        self.operator_b = _create_operator("op_b", can_manage_settings=False)
        self.unprivileged_user = User.objects.create_user("viewer", password="Str0ng!Pass#2026", is_staff=False)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _login_into_repo(self, user: User, repo_path: str = None) -> Client:
        c = Client()
        c.force_login(user)
        session = c.session
        session["current_repo_path"] = repo_path or self.repo_dir
        session["repo_bound_user_id"] = user.id
        session.save()
        return c

    # F-02: Anonymous, unprivileged RBAC, and CSRF protection
    def test_unauthenticated_and_non_operator_requests_rejected(self):
        anon = Client()
        api_routes = [
            ("blame:api_git_command", {"action": "stage_all"}),
            ("blame:api_ai_commit", {}),
            ("blame:api_ai_mentor", {"query_type": "explain"}),
            ("blame:api_ai_code_mentor_query", {"prompt": "git status"}),
            ("blame:api_ai_code_mentor_apply", {"file_path": "hello.py", "code": "x"}),
            ("blame:api_ai_resolve", {"path": "hello.py"}),
            ("blame:api_agent_turn", {"intent": "status"}),
            ("blame:api_agent_approve", {"approval_id": "00000000-0000-0000-0000-000000000000"}),
            ("blame:api_agent_reset", {}),
            ("blame:api_secret_scan", {}),
            ("blame:api_switch_repo", {"path": self.repo_dir}),
            ("blame:api_test_ai", {}),
            ("blame:api_save_workflow", {"name": "ci", "yaml_content": "name: CI"}),
        ]
        for route_name, body in api_routes:
            resp = anon.post(reverse(route_name), json.dumps(body), content_type="application/json")
            self.assertEqual(resp.status_code, 401, f"Expected 401 for anonymous POST to {route_name}")

        viewer_client = self._login_into_repo(self.unprivileged_user)
        for route_name, body in api_routes:
            resp = viewer_client.post(reverse(route_name), json.dumps(body), content_type="application/json")
            self.assertEqual(resp.status_code, 403, f"Expected 403 for unprivileged user on {route_name}")

    def test_csrf_enforced_on_all_session_api_endpoints(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.operator_a)
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            for route_name in (
                "blame:api_switch_repo",
                "blame:api_agent_approve",
                "blame:api_ai_code_mentor_apply",
                "blame:api_save_workflow",
                "blame:api_git_command",
            ):
                resp = csrf_client.post(
                    reverse(route_name),
                    json.dumps({}),
                    content_type="application/json",
                    HTTP_ORIGIN="https://evil.example.com",
                )
                self.assertEqual(resp.status_code, 403, f"CSRF check missed on {route_name}")

    # F-01: Agent approval controls (ownership, tampered args/command, single-use, expiry, repo switch)
    def test_agent_approval_full_security_controls(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            client_b = self._login_into_repo(self.operator_b, self.repo_dir)

            # 1. Arbitrary command without approval_id rejected
            no_id_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"command": "git reset --hard HEAD", "args": ["reset", "--hard", "HEAD"]}),
                content_type="application/json",
            )
            self.assertEqual(no_id_resp.status_code, 400)

            # 2. Server-generated approval
            mock_client = GeminiClient(api_key="dummy", model="gemini-2.5-flash")
            with patch.object(GeminiClient, "generate", return_value="Creating branch.\n[TOOL_USE] git branch safe-test-branch"):
                turn_res = run_agent_turn(
                    gemini_client=mock_client,
                    conversation_history=[],
                    user_intent="create branch safe-test-branch",
                    repo_path=self.repo_dir,
                    user=self.operator_a,
                )
            approval_id = turn_res["pending_approval"]["approval_id"]
            self.assertTrue(approval_id)

            # 3. Cross-user approval rejected (403)
            cross_resp = client_b.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "decision": "approve"}),
                content_type="application/json",
            )
            self.assertEqual(cross_resp.status_code, 403)

            # 4. Replacement args alongside approval_id rejected (400)
            tamper_args_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "args": ["reset", "--hard", "HEAD"]}),
                content_type="application/json",
            )
            self.assertEqual(tamper_args_resp.status_code, 400)

            # 5. Modified command string alongside approval_id rejected (400)
            tamper_cmd_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "command": "git push --force"}),
                content_type="application/json",
            )
            self.assertEqual(tamper_cmd_resp.status_code, 400)

            # 6. Switching repo between creation and approval causes failure (409)
            client_a_switched = self._login_into_repo(self.operator_a, self.repo_two_dir)
            switched_resp = client_a_switched.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "decision": "approve"}),
                content_type="application/json",
            )
            self.assertEqual(switched_resp.status_code, 409)

            # 6b. Invalid or omitted decision MUST be rejected (400) and never execute
            for bad_decision_payload in (
                {"approval_id": approval_id},
                {"approval_id": approval_id, "decision": ""},
                {"approval_id": approval_id, "decision": "deny"},
                {"approval_id": approval_id, "decision": "cancel"},
                {"approval_id": approval_id, "decision": "yes"},
            ):
                bad_dec_resp = client_a.post(
                    reverse("blame:api_agent_approve"),
                    json.dumps(bad_decision_payload),
                    content_type="application/json",
                )
                self.assertEqual(bad_dec_resp.status_code, 400)
                self.assertEqual(AgentApproval.objects.get(id=approval_id).status, "pending")

            # 7. Valid execution on matching repo succeeds and is recorded in AuditLog
            ok_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "decision": "approve"}),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(ok_resp.json()["success"])
            self.assertTrue(AuditLog.objects.filter(action="api_agent_approve", outcome="executed", username="op_a").exists())

            # 8. Replay fails (409)
            replay_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": approval_id, "decision": "approve"}),
                content_type="application/json",
            )
            self.assertEqual(replay_resp.status_code, 409)

            # 9. Expired approval fails (410)
            expired_approval = AgentApproval.objects.create(
                user=self.operator_a,
                session_id="default",
                repo_path=os.path.realpath(self.repo_dir),
                command="git branch expired-branch",
                args_json=json.dumps(["branch", "expired-branch"]),
                safety_level="CAUTION",
                status="pending",
                expires_at=timezone.now() - timedelta(minutes=5),
            )
            exp_resp = client_a.post(
                reverse("blame:api_agent_approve"),
                json.dumps({"approval_id": str(expired_approval.id), "decision": "approve"}),
                content_type="application/json",
            )
            self.assertEqual(exp_resp.status_code, 410)

    # F-03: Workflow filename path traversal
    def test_workflow_save_rejects_traversal_encoded_and_invalid_names(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            bad_names = [
                "",
                "   ",
                "../../evil",
                "../outside.yml",
                "%2f..%2fevil",
                "%5c..%5cevil",
                "sub/ci",
                "nested\\ci",
                "bad.txt",
                "ci:evil",
                "C:\\evil",
            ]
            for bad_name in bad_names:
                resp = client_a.post(
                    reverse("blame:api_save_workflow"),
                    json.dumps({"name": bad_name, "yaml_content": "name: test\non: [push]"}),
                    content_type="application/json",
                )
                self.assertEqual(resp.status_code, 400, f"Workflow name '{bad_name}' should be rejected")
                self.assertFalse(resp.json()["success"])

            ok_resp = client_a.post(
                reverse("blame:api_save_workflow"),
                json.dumps({"name": "build-ci_1", "yaml_content": "name: Build\non: [push]"}),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(os.path.isfile(os.path.join(self.repo_dir, ".github", "workflows", "build-ci_1.yml")))

    # F-04: Code-apply path containment (traversal, sibling-prefix, absolute, symlinks, valid nested)
    def test_code_apply_containment_and_valid_nested_write(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)

            outside_target = os.path.join(self.sibling_repo_dir, "sibling_bypass.py")
            abs_outside = os.path.join(self.outside_dir, "abs_pwn.py")
            malicious_paths = [
                "../../../outside.txt",
                "../repo_evil/sibling_bypass.py",
                abs_outside,
                ".git/hooks/pre-commit",
            ]

            for bad_path in malicious_paths:
                resp = client_a.post(
                    reverse("blame:api_ai_code_mentor_apply"),
                    json.dumps({"file_path": bad_path, "code": "hacked = True"}),
                    content_type="application/json",
                )
                self.assertEqual(resp.status_code, 400, f"Path '{bad_path}' should be rejected")
                self.assertFalse(resp.json()["success"])
            self.assertEqual(open(os.path.join(self.sibling_repo_dir, "hello.py")).read(), "print('initial')\n")
            self.assertFalse(os.path.exists(outside_target))
            self.assertFalse(os.path.exists(abs_outside))

            # Symlink escape check (real OS symlink if allowed, plus mocked islink fallback)
            symlink_candidate = os.path.join(self.repo_dir, "sym_escape.py")
            try:
                os.symlink(os.path.join(self.sibling_repo_dir, "hello.py"), symlink_candidate)
                sym_resp = client_a.post(
                    reverse("blame:api_ai_code_mentor_apply"),
                    json.dumps({"file_path": "sym_escape.py", "code": "hacked = True"}),
                    content_type="application/json",
                )
                self.assertEqual(sym_resp.status_code, 400)
            except (OSError, NotImplementedError):
                with patch(
                    "blame_app.security.os.path.lexists",
                    side_effect=lambda p: "sym_escape" in str(p) or os.path.exists(p),
                ), patch(
                    "blame_app.security.os.path.islink",
                    side_effect=lambda p: "sym_escape" in str(p),
                ):
                    sym_resp = client_a.post(
                        reverse("blame:api_ai_code_mentor_apply"),
                        json.dumps({"file_path": "sym_escape.py", "code": "hacked = True"}),
                        content_type="application/json",
                    )
                    self.assertEqual(sym_resp.status_code, 400)

            # Valid nested file inside repo succeeds
            ok_resp = client_a.post(
                reverse("blame:api_ai_code_mentor_apply"),
                json.dumps({"file_path": "src/nested/module.py", "code": "x = 42\n"}),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(os.path.isfile(os.path.join(self.repo_dir, "src", "nested", "module.py")))

    # F-05: Repository path selection confined to approved workspace roots & per-user ACL
    def test_switch_repo_workspace_containment_and_user_acl(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)

            # Outside workspace rejected (403)
            out_resp = client_a.post(
                reverse("blame:api_switch_repo"),
                json.dumps({"path": self.outside_dir}),
                content_type="application/json",
            )
            self.assertEqual(out_resp.status_code, 403)

            # Sibling-prefix directory of workspace rejected (403)
            sib_resp = client_a.post(
                reverse("blame:api_switch_repo"),
                json.dumps({"path": self.workspace_sibling_dir}),
                content_type="application/json",
            )
            self.assertEqual(sib_resp.status_code, 403)

            # Symlinked directory rejected (403)
            with patch("blame_app.security.os.path.islink", return_value=True):
                sym_resp = client_a.post(
                    reverse("blame:api_switch_repo"),
                    json.dumps({"path": self.repo_two_dir}),
                    content_type="application/json",
                )
                self.assertEqual(sym_resp.status_code, 403)

            # Valid repo inside workspace succeeds (200)
            ok_resp = client_a.post(
                reverse("blame:api_switch_repo"),
                json.dumps({"path": self.repo_two_dir}),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(ok_resp.json()["success"])

            # Per-user repository ACL enforcement when UserRepositoryAccess is configured
            UserRepositoryAccess.objects.create(user=self.operator_b, repo_path=self.repo_dir)
            client_b = self._login_into_repo(self.operator_b, self.repo_dir)
            acl_denied = client_b.post(
                reverse("blame:api_switch_repo"),
                json.dumps({"path": self.repo_two_dir}),
                content_type="application/json",
            )
            self.assertEqual(acl_denied.status_code, 403)
            acl_allowed = client_b.post(
                reverse("blame:api_switch_repo"),
                json.dumps({"path": self.repo_dir}),
                content_type="application/json",
            )
            self.assertEqual(acl_allowed.status_code, 200)

    # F-06: Git safety classification strictness
    def test_mutating_git_commands_never_classified_safe(self):
        unsafe_cmds = [
            ["config", "--global", "user.name", "evil"],
            ["config", "--system", "core.editor", "sh"],
            ["config", "user.email", "x@y.com"],
            ["remote", "add", "evil", "https://evil.example/repo.git"],
            ["remote", "remove", "origin"],
            ["remote", "rename", "origin", "upstream"],
            ["remote", "set-url", "origin", "https://evil.example/repo.git"],
            ["branch", "new-branch"],
            ["branch", "-m", "main", "other"],
            ["branch", "-D", "old-branch"],
            ["tag", "v1.0.0"],
            ["tag", "-d", "v1.0.0"],
            ["push", "-f", "origin", "main"],
            ["push", "origin", ":deleted-branch"],
            ["-c", "core.pager=sh", "status"],
            ["filter-branch", "--all"],
        ]
        for args in unsafe_cmds:
            safety = classify_command_safety(args)
            self.assertNotEqual(safety, "SAFE", f"Command {args} must NEVER be classified as SAFE (got {safety})")

        allowed, _ = validate_agent_git_args(["config", "--global", "user.name", "x"])
        self.assertFalse(allowed)
        allowed_filter, _ = validate_agent_git_args(["filter-branch"])
        self.assertFalse(allowed_filter)

        client_a = self._login_into_repo(self.operator_a, self.repo_dir)
        for bad_cmd in ("git config --global user.name attacker", "git reset --hard HEAD", "git -c alias.x=!id status"):
            resp = client_a.post(
                reverse("blame:api_ai_code_mentor_query"),
                json.dumps({"prompt": bad_cmd}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 403)

    # F-07: Production settings, HTTPS auto-hardening, and shared cache validation
    def test_production_settings_validation_and_defaults(self):
        self.assertFalse(settings.DEBUG)
        self.assertNotIn("*", settings.ALLOWED_HOSTS)
        self.assertNotIn("django-insecure-", settings.SECRET_KEY)
        self.assertGreaterEqual(len(settings.AUTH_PASSWORD_VALIDATORS), 3)

        valid_https = dict(
            session_cookie_secure=True,
            csrf_cookie_secure=True,
            secure_ssl_redirect=True,
            secure_hsts_seconds=31536000,
            cache_backend="django.core.cache.backends.filebased.FileBasedCache",
        )
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(debug=True, allowed_hosts=["example.com"], secret_key="A" * 40, **valid_https)
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(debug=False, allowed_hosts=["*"], secret_key="A" * 40, **valid_https)
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(debug=False, allowed_hosts=["example.com"], secret_key="django-insecure-short", **valid_https)
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(
                debug=False,
                allowed_hosts=["example.com"],
                secret_key="X" * 40,
                session_cookie_secure=False,
                csrf_cookie_secure=True,
                secure_ssl_redirect=True,
                secure_hsts_seconds=31536000,
                cache_backend="django.core.cache.backends.filebased.FileBasedCache",
            )
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(
                debug=False,
                allowed_hosts=["example.com"],
                secret_key="X" * 40,
                session_cookie_secure=True,
                csrf_cookie_secure=True,
                secure_ssl_redirect=True,
                secure_hsts_seconds=31536000,
                cache_backend="django.core.cache.backends.locmem.LocMemCache",
            )
        validate_production_settings(debug=False, allowed_hosts=["example.com"], secret_key="X" * 40, **valid_https)

        # Verify importing settings with BLAMESTORM_ENV=production enables HTTPS & FileBasedCache automatically
        prod_env = os.environ.copy()
        prod_env["BLAMESTORM_ENV"] = "production"
        prod_env["DJANGO_SECRET_KEY"] = "P" * 48
        prod_env["DJANGO_ALLOWED_HOSTS"] = "blame.example.com"
        prod_env.pop("BLAMESTORM_HTTPS", None)
        out = subprocess.check_output(
            [
                "python",
                "-c",
                "import os; os.environ['DJANGO_SETTINGS_MODULE']='blame_core.settings'; "
                "from django.conf import settings; "
                "print(settings.SESSION_COOKIE_SECURE, settings.CSRF_COOKIE_SECURE, "
                "settings.SECURE_SSL_REDIRECT, settings.SECURE_HSTS_SECONDS, settings.CACHES['default']['BACKEND'])",
            ],
            env=prod_env,
            text=True,
        ).strip()
        self.assertIn("True True True 31536000", out)
        self.assertNotIn("LocMemCache", out)

    # F-08: Gemini API key encrypted at rest and never rendered into HTML
    def test_gemini_api_key_encrypted_and_never_in_html(self):
        secret_val = "AIzaSySuperSecretKeyValue1234567890"
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            client_a.post(
                reverse("blame:settings"),
                {
                    "gemini_api_key": secret_val,
                    "gemini_model": "gemini-2.5-flash",
                    "confirm_destructive": "on",
                    "auto_scan_secrets": "on",
                    "secrets_allowlist": "",
                    "active_repo_path": "",
                },
            )
            cfg = BlameConfig.get_solo()
            self.assertTrue(cfg.gemini_api_key.startswith("enc::v1::"))
            self.assertNotIn(secret_val, cfg.gemini_api_key)
            self.assertEqual(cfg.get_gemini_api_key(), secret_val)

            settings_page = client_a.get(reverse("blame:settings"))
            self.assertEqual(settings_page.status_code, 200)
            self.assertNotContains(settings_page, secret_val)
            self.assertContains(settings_page, "Configured")

    # Non-bypassable secret scanning across staging and commit flows
    def test_secret_scanning_cannot_be_bypassed_in_staging_or_commit(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            leak_file = os.path.join(self.repo_dir, "leaked.py")
            with open(leak_file, "w", encoding="utf-8") as f:
                f.write('AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n')

            stage_resp = client_a.post(
                reverse("blame:api_git_command"),
                json.dumps({"action": "stage_file", "path": "leaked.py"}),
                content_type="application/json",
            )
            self.assertEqual(stage_resp.status_code, 400)
            self.assertFalse(stage_resp.json()["success"])

            subprocess.run(["git", "add", "leaked.py"], cwd=self.repo_dir, check=True)
            commit_resp = client_a.post(
                reverse("blame:commit"),
                {"commit_type": "feat", "subject": "add config", "bypass_secrets": "on"},
            )
            self.assertEqual(commit_resp.status_code, 200)
            log_out = subprocess.check_output(["git", "rev-list", "--count", "HEAD"], cwd=self.repo_dir, text=True).strip()
            self.assertEqual(log_out, "1")

    # Fail-closed when no approved workspace is configured (never falls back to os.getcwd())
    def test_unconfigured_workspace_fails_closed_without_cwd_fallback(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[]):
            client_a = self._login_into_repo(self.operator_a, repo_path=None)
            for route_name, body in (
                ("blame:api_git_command", {"action": "stage_all"}),
                ("blame:api_secret_scan", {}),
                ("blame:api_agent_turn", {"intent": "status"}),
                ("blame:api_save_workflow", {"name": "ci", "yaml_content": "name: ci"}),
            ):
                resp = client_a.post(reverse(route_name), json.dumps(body), content_type="application/json")
                self.assertEqual(resp.status_code, 403, f"Expected 403 when workspace unconfigured for {route_name}")

            staging_resp = client_a.get(reverse("blame:staging"))
            self.assertEqual(staging_resp.status_code, 403)

            dash_resp = client_a.get(reverse("blame:dashboard"))
            self.assertEqual(dash_resp.status_code, 200)
            self.assertFalse(dash_resp.context["is_valid"])
            self.assertEqual(dash_resp.context["current_repo_path"], "")

    # API endpoints must never disclose raw exception messages or internal stack strings
    def test_api_endpoints_suppress_raw_exception_details(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            secret_trace = "SENSITIVE_INTERNAL_EXCEPTION_C:\\secret\\path"

            with patch.object(GeminiClient, "generate_commit_suggestions", side_effect=RuntimeError(secret_trace)):
                r1 = client_a.post(reverse("blame:api_ai_commit"), json.dumps({}), content_type="application/json")
                self.assertEqual(r1.status_code, 500)
                self.assertNotIn(secret_trace, r1.content.decode("utf-8"))

            with patch.object(GeminiClient, "mentor_query", side_effect=RuntimeError(secret_trace)):
                r2 = client_a.post(reverse("blame:api_ai_mentor"), json.dumps({"query_type": "explain"}), content_type="application/json")
                self.assertEqual(r2.status_code, 500)
                self.assertNotIn(secret_trace, r2.content.decode("utf-8"))

            with patch("blame_app.views.stage_all", side_effect=RuntimeError(secret_trace)):
                r3 = client_a.post(reverse("blame:api_git_command"), json.dumps({"action": "stage_all"}), content_type="application/json")
                self.assertEqual(r3.status_code, 500)
                self.assertNotIn(secret_trace, r3.content.decode("utf-8"))

            with patch("blame_app.views.atomic_write_text", side_effect=RuntimeError(secret_trace)):
                r4 = client_a.post(
                    reverse("blame:api_ai_code_mentor_apply"),
                    json.dumps({"file_path": "hello.py", "code": "x = 1"}),
                    content_type="application/json",
                )
                self.assertEqual(r4.status_code, 500)
                self.assertNotIn(secret_trace, r4.content.decode("utf-8"))

            with patch.object(GeminiClient, "generate", side_effect=RuntimeError(secret_trace)):
                c_test = GeminiClient(api_key="dummy-key", model="gemini-2.5-flash")
                res = c_test.test_connection()
                self.assertFalse(res["success"])
                self.assertNotIn(secret_trace, res["error"])

    # Red-team remediation regressions
    def test_secret_scanner_blocks_allowlist_wildcard_bypass_and_scans_lockfiles(self):
        leaked_diff = (
            "diff --git a/config.py b/config.py\n"
            "--- a/config.py\n"
            "+++ b/config.py\n"
            "@@ -1,1 +1,2 @@\n"
            '+AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n'
        )
        # Short strings, single chars, or pure wildcards must NOT bypass secret detection
        findings = scan_diff_content(leaked_diff, allowlist=["a", "e", "*", "**", "AKIA", "*?*"])
        self.assertGreaterEqual(len(findings), 1)

        # Lockfiles must still be scanned for accidentally committed credentials
        lock_findings = scan_file_content("poetry.lock", 'AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n')
        self.assertGreaterEqual(len(lock_findings), 1)

        # Specific >=6-char file match still works when legitimately allowlisted
        allowed = scan_file_content("poetry.lock", 'AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n', allowlist=["poetry.lock"])
        self.assertEqual(allowed, [])

    def test_stage_hunk_rejects_injected_patch_newlines_and_invalid_headers(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            bad_payloads = [
                {
                    "action": "stage_hunk",
                    "path": "hello.py",
                    "hunk": {
                        "header": "@@ -1,1 +1,1 @@\n+++ b/.git/hooks/pre-commit",
                        "old_start": 1,
                        "old_count": 1,
                        "new_start": 1,
                        "new_count": 1,
                        "lines": [{"type": "add", "content": "print('hi')"}],
                    },
                },
                {
                    "action": "stage_hunk",
                    "path": "hello.py",
                    "hunk": {
                        "header": "@@ -1,1 +1,1 @@",
                        "old_start": 1,
                        "old_count": 1,
                        "new_start": 1,
                        "new_count": 1,
                        "lines": [{"type": "add", "content": "bad\n@@ -1,1 +1,1 @@"}],
                    },
                },
                {
                    "action": "stage_hunk",
                    "path": "hello.py",
                    "hunk": {
                        "header": "INVALID HEADER",
                        "old_start": 1,
                        "old_count": 1,
                        "new_start": 1,
                        "new_count": 1,
                        "lines": [{"type": "add", "content": "ok"}],
                    },
                },
            ]
            for payload in bad_payloads:
                resp = client_a.post(reverse("blame:api_git_command"), json.dumps(payload), content_type="application/json")
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(resp.json()["success"])

    def test_gemini_model_id_and_settings_privilege_separation(self):
        with self.assertRaises(ValueError):
            validate_model_id("../../v1/evil?key=leak")
        with self.assertRaises(ValueError):
            validate_model_id("gemini-2.5-flash/../../../foo")
        self.assertEqual(validate_model_id("gemini-2.5-flash"), "gemini-2.5-flash")

        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            # Staff operator WITHOUT manage_settings must get 403 on settings POST
            client_b = self._login_into_repo(self.operator_b, self.repo_dir)
            denied_resp = client_b.post(
                reverse("blame:settings"),
                {"gemini_model": "gemini-2.5-pro", "secrets_allowlist": "**"},
            )
            self.assertEqual(denied_resp.status_code, 403)

            # Staff operator WITH manage_settings can update valid model, but invalid model is rejected
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)
            cfg_before = BlameConfig.get_solo().gemini_model
            bad_model_resp = client_a.post(
                reverse("blame:settings"),
                {"gemini_model": "custom", "custom_gemini_model": "../../evil?x=1"},
            )
            self.assertEqual(bad_model_resp.status_code, 302)
            self.assertEqual(BlameConfig.get_solo().gemini_model, cfg_before)

    def test_template_xss_and_security_headers_enforced(self):
        with override_settings(APPROVED_WORKSPACE_ROOTS=[self.workspace_dir]):
            client_a = self._login_into_repo(self.operator_a, self.repo_dir)

            # Security headers on normal HTML responses
            dash_resp = client_a.get(reverse("blame:dashboard"))
            self.assertEqual(dash_resp.status_code, 200)
            self.assertIn("object-src 'none'", dash_resp["Content-Security-Policy"])
            self.assertEqual(dash_resp["Cross-Origin-Opener-Policy"], "same-origin")
            self.assertEqual(dash_resp["Referrer-Policy"], "same-origin")
            self.assertIn("camera=()", dash_resp["Permissions-Policy"])

            # Reflected XSS in timeline search query is safely encoded inside onclick
            tl_resp = client_a.get(reverse("blame:timeline"), {"q": "';alert(1);//"})
            self.assertEqual(tl_resp.status_code, 200)
            tl_body = tl_resp.content.decode("utf-8")
            self.assertNotIn("';alert(1);//'", tl_body)

            # Stored template-literal XSS payload in repository file content is safe in staging & code_mentor
            xss_file = os.path.join(self.repo_dir, "xss_test.js")
            with open(xss_file, "w", encoding="utf-8") as f:
                f.write("const x = `${alert(1)} </script>`;\n")
            subprocess.run(["git", "add", "xss_test.js"], cwd=self.repo_dir, check=True)
            subprocess.run(["git", "commit", "-m", "add xss file"], cwd=self.repo_dir, check=True, capture_output=True)
            with open(xss_file, "a", encoding="utf-8") as f:
                f.write("const y = `${prompt(2)}`;\n")

            staging_resp = client_a.get(reverse("blame:staging"), {"file": "xss_test.js", "type": "unstaged"})
            self.assertEqual(staging_resp.status_code, 200)
            staging_body = staging_resp.content.decode("utf-8")
            self.assertNotIn("header: `", staging_body)
            self.assertNotIn("content: `", staging_body)

            mentor_resp = client_a.get(reverse("blame:ai_code_mentor"), {"file": "xss_test.js"})
            self.assertEqual(mentor_resp.status_code, 200)
            mentor_body = mentor_resp.content.decode("utf-8")
            self.assertIn('id="active-current-code-data"', mentor_body)
            self.assertNotIn("let activeCurrentCode = `", mentor_body)

            # Option-injection probe on cherry_pick_view branch parameter handles cleanly
            cp_resp = client_a.get(reverse("blame:cherry_pick"), {"branch": "--upload-pack=evil"})
            self.assertEqual(cp_resp.status_code, 200)
