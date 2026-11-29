"""Mail bootstrap uses fake gcloud only; real commands are never executed."""

import json
import os
import subprocess

import pytest

from tests.deploy.test_cloudrun_script import (
    APP_PASSWORD,
    APPLE_ID,
    FAKE_GCLOUD,
    GITHUB_ID,
    GITHUB_SECRET,
    OWNER_ID,
    REPO,
)

SCRIPT = REPO / "deploy/cloudrun/deploy-mail.sh"
SECRETS = {
    "icloud-mail-app-password",
    "icloud-mcp-mail-github-client-secret",
    "icloud-mcp-mail-jwt-signing-key",
}


@pytest.fixture
def bootstrap(tmp_path):
    binary = tmp_path / "gcloud"
    # Preserve argv boundaries too: display names must arrive as one flag argument.
    binary.write_text(FAKE_GCLOUD.replace(
        'echo "$*" >> "$FAKE_LOG_DIR/args.log"',
        '''python3 -c 'import json, os, sys; open(os.environ["FAKE_LOG_DIR"]+"/argv.jsonl", "a").write(json.dumps(sys.argv[1:])+"\\n")' "$@"
echo "$*" >> "$FAKE_LOG_DIR/args.log"''',
    ))
    binary.chmod(0o755)

    def go(name="Jed M., Jr.", imap="", addresses="", exists=False, again=False):
        env = {
            **os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "FAKE_LOG_DIR": str(tmp_path), "FAKE_SERVICE_EXISTS": "1" if exists else "",
            # The script must not confuse the inherited application SERVICE with its name.
            "SERVICE": "calendar",
        }
        typed = f"\n{GITHUB_ID}\n{OWNER_ID}\n{APPLE_ID}\n{imap}\n{name}\n{addresses}\n{GITHUB_SECRET}\n{APP_PASSWORD}\n"
        result = subprocess.run(
            ["bash", str(SCRIPT), "my-project", *(["--bootstrap-again"] if again else [])],
            input=typed, text=True, capture_output=True, env=env, cwd=REPO, timeout=60, check=False,
        )
        calls = [json.loads(line) for line in (tmp_path / "argv.jsonl").read_text().splitlines()]
        stdin = (tmp_path / "stdin.log").read_text() if (tmp_path / "stdin.log").exists() else ""
        return result, calls, stdin

    return go


def deploy_env(calls):
    deploy = next(c for c in calls if c[:2] == ["run", "deploy"])
    flag = deploy[deploy.index("--set-env-vars") + 1]
    assert flag.startswith("^|^")
    return deploy, dict(p.split("=", 1) for p in flag[3:].split("|"))


def test_mail_secret_stdin_and_minimum_permissions(bootstrap):
    result, calls, stdin = bootstrap()
    assert result.returncode == 0, result.stderr
    for secret in (GITHUB_SECRET, APP_PASSWORD):
        assert secret in stdin
        assert secret not in str(calls) + result.stdout + result.stderr
    key = stdin.split("--- secrets create icloud-mcp-mail-jwt-signing-key\n")[1].splitlines()[0]
    assert len(key) >= 32 and key not in str(calls) + result.stdout + result.stderr
    grants = [c for c in calls if c[:2] == ["secrets", "add-iam-policy-binding"]]
    assert {c[2] for c in grants} == SECRETS
    for grant in grants:
        assert "--member=serviceAccount:icloud-mcp-mail-run@my-project.iam.gserviceaccount.com" in grant
        assert "--role=roles/secretmanager.secretAccessor" in grant
    for call in calls:
        if call[:2] == ["projects", "add-iam-policy-binding"]:
            assert "--role=roles/datastore.user" in call
        if "--data-file=-" in call:
            assert call[2] in SECRETS
        assert not any(a.startswith("--data-file=") and a != "--data-file=-" for a in call)
    enabled = next(i for i, c in enumerate(calls) if c[:2] == ["services", "enable"])
    assert enabled < next(i for i, c in enumerate(calls) if c[:2] == ["secrets", "create"])
    assert "NEW GitHub OAuth App" in result.stdout and '"Token expiration" opted out' in result.stdout
    assert "https://icloud-mcp-mail-123456789.us-central1.run.app/auth/callback" in result.stdout


def test_mail_bootstrap_is_read_only_and_delimiter_preserves_values(bootstrap):
    result, calls, _ = bootstrap()
    assert result.returncode == 0, result.stderr
    deploy, env = deploy_env(calls)
    assert deploy[2] == "icloud-mcp-mail"
    for flag, value in (("--max-instances", "1"), ("--memory", "512Mi"), ("--timeout", "300")):
        assert deploy[deploy.index(flag) + 1] == value
    assert "--allow-unauthenticated" in deploy
    assert env.items() >= {
        "SERVICE": "mail", "ENABLE_MAIL": "true", "ICLOUD_MAIL_ADDRESS": APPLE_ID,
        "MAIL_FROM_NAME": "Jed M., Jr.", "MAIL_FROM_ADDRESSES": APPLE_ID,
        "ALLOW_MAIL_WRITES": "false", "ALLOW_MAIL_SEND": "false", "MAIL_SEND_STORE": "firestore",
        "MAIL_SENT_COPY": "append", "STATE_BACKEND": "firestore", "STATE_NAMESPACE": "mail",
        "GOOGLE_CLOUD_PROJECT": "my-project", "GITHUB_CLIENT_ID": GITHUB_ID,
        "ALLOWED_GITHUB_USER_ID": OWNER_ID, "DISPLAY_TIMEZONES": "Asia/Tokyo,Asia/Manila",
    }.items()
    assert "ICLOUD_IMAP_USER" not in env and "ICLOUD_APPLE_ID" not in env
    assert deploy[deploy.index("--set-secrets") + 1] == (
        "ICLOUD_MAIL_APP_PASSWORD=icloud-mail-app-password:latest,"
        "GITHUB_CLIENT_SECRET=icloud-mcp-mail-github-client-secret:latest,"
        "JWT_SIGNING_KEY=icloud-mcp-mail-jwt-signing-key:latest"
    )


def test_optional_imap_and_multiple_from_addresses(bootstrap):
    result, calls, _ = bootstrap(imap="login@example.com", addresses="one@example.com,two@example.com")
    assert result.returncode == 0, result.stderr
    _, env = deploy_env(calls)
    assert env["ICLOUD_IMAP_USER"] == "login@example.com"
    assert env["MAIL_FROM_ADDRESSES"] == "one@example.com,two@example.com"


@pytest.mark.parametrize("field", ["name", "imap", "addresses"])
def test_delimiter_is_refused_before_secret_input_or_deploy(bootstrap, field):
    result, calls, stdin = bootstrap(**{field: "bad|value"})
    assert result.returncode != 0 and "delimiter" in result.stderr
    assert stdin == "" and not any(c[:2] == ["run", "deploy"] for c in calls)


def test_existing_mail_service_refuses_bootstrap(bootstrap):
    result, calls, _ = bootstrap(exists=True)
    assert result.returncode == 3 and "release.sh" in result.stderr
    assert not any(c[:2] == ["run", "deploy"] for c in calls)


def test_explicit_bootstrap_again(bootstrap):
    result, calls, _ = bootstrap(exists=True, again=True)
    assert result.returncode == 0, result.stderr
    assert deploy_env(calls)[1]["ALLOW_MAIL_SEND"] == "false"
