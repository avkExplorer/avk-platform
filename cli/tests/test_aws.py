"""The AWS lab commands with a fake shell: nothing here touches AWS, Docker or the network."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from avk import aws, config
from avk.deployer import trust

DIGEST = "sha256:" + "a" * 64
START = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
CONTRACT = {"port": 8080, "health": {"ready": "/readyz"}, "smoke": [{"path": "/api/v1/ping", "expect": 200, "contains": "pong"}],
            "env": ["SPRING_DATASOURCE_URL", "SPRING_DATASOURCE_USERNAME", "SPRING_DATASOURCE_PASSWORD", "OIDC_CLIENT_SECRET", "SMTP_PORT", "SMTP_SSL"],
            "migrations": {"tool": "flyway", "command": ["java", "-jar", "/app/app.jar", "--migrate-only"]}}


class FakeShell:
    def __init__(self, tagged=None, fail_on=None, task_exit=0, stopped_reason="", account="123456789012", login=True):
        self.calls = []
        self.tagged = tagged or []
        self.fail_on = fail_on
        self.task_exit = task_exit
        self.stopped_reason = stopped_reason
        self.account = account
        self.login = login

    def tf_args(self, argv):
        return argv[argv.index(aws.TF_IMAGE) + 1:] if aws.TF_IMAGE in argv else None

    def __call__(self, argv, env=None):
        self.calls.append((argv, env or {}))
        if argv[:3] == ["aws", "sts", "get-caller-identity"]:
            return 0, json.dumps({"Account": self.account}), ""
        if argv[:4] == ["aws", "configure", "get", "login_session"]:
            return (0, "arn:aws:iam::123456789012:user/avk-admin\n", "") if self.login else (1, "", "")
        if argv[:3] == ["aws", "configure", "export-credentials"]:
            return 0, json.dumps({"AccessKeyId": "AKIATEST", "SecretAccessKey": "SECRETVALUE123", "SessionToken": "tok"}), ""
        tf = self.tf_args(argv)
        if tf is not None:
            if self.fail_on and self.fail_on in tf:
                return 1, "", "boom"
            if tf[0] == "output":
                return 0, json.dumps({
                    "cluster": {"value": "avk-lab-hello"}, "migrate_task_definition": {"value": "arn:td"},
                    "subnets": {"value": ["subnet-1", "subnet-2"]}, "task_security_group": {"value": "sg-1"},
                    "state_bucket": {"value": "avk-lab-tfstate-123"}, "account_id": {"value": "123456789012"},
                    "deploy_role_arns": {"value": {"hello": "arn:role"}}}), ""
            return 0, "ok", ""
        if argv[:3] == ["aws", "ecs", "run-task"]:
            return 0, json.dumps({"tasks": [{"taskArn": "arn:task"}]}), ""
        if argv[:3] == ["aws", "ecs", "wait"]:
            return 0, "", ""
        if argv[:3] == ["aws", "ecs", "describe-tasks"]:
            return 0, json.dumps({"tasks": [{"stoppedReason": self.stopped_reason, "containers": [{"exitCode": self.task_exit}]}]}), ""
        if argv[:2] == ["aws", "resourcegroupstaggingapi"]:
            return 0, json.dumps({"ResourceTagMappingList": [{"ResourceARN": a} for a in self.tagged]}), ""
        if argv[:2] == ["aws", "ce"]:
            return 0, json.dumps({"ResultsByTime": [{"Total": {"UnblendedCost": {"Amount": "0.31"}}}]}), ""
        return 0, "{}", ""

    def terraform_verbs(self):
        return [t[0] for argv, _ in self.calls if (t := self.tf_args(argv))]


def make_lab(shell, verdict=None, answers=None, http=None, tmp_home=True):
    platform = config.Platform(domain="avkaiexplorer.com", github_owner="avkExplorer", apps=[{"name": "hello", "repo": "avkExplorer/hello"}],
                               raw={"apps": [{"name": "hello", "repo": "avkExplorer/hello"}]})
    said = []
    lab = aws.Lab(platform=platform, shell=shell, say=said.append, sleep=lambda s: None, now=lambda: START + timedelta(hours=3),
                  http=http or (lambda url: (200, '{"message":"pong"}')),
                  trust_check=lambda raw, owner, t: verdict or trust.Verdict(True, "", "trusted"),
                  contract_loader=lambda app: CONTRACT,
                  secrets_loader=lambda: {"CLOUDFLARE_API_TOKEN": "cf-token", "CLOUDFLARE_ZONE_ID": "zone"},
                  login_cache=config.avk_home() / "login-cache",
                  ask=lambda prompt: (answers or ["yes"]).pop(0))
    lab.said = said
    return lab


@pytest.fixture(autouse=True)
def lab_account():
    aws.write_json(aws.account_path(), {"profile": "avk", "account_id": "123456789012"})


@pytest.fixture
def bootstrapped():
    aws.write_json(aws.bootstrap_path(), {"bucket": "avk-lab-tfstate-123", "account_id": "123456789012"})


def test_hourly_estimate_stays_a_few_cents():
    assert 0.05 < aws.hourly_estimate() < 0.12


def test_lab_env_uses_placeholders_and_skips_database_values():
    env = aws.lab_env(CONTRACT["env"])
    assert "SPRING_DATASOURCE_URL" not in env and "SPRING_DATASOURCE_PASSWORD" not in env
    assert env["OIDC_CLIENT_SECRET"] == aws.LAB_PLACEHOLDER
    assert env["SMTP_PORT"] == "25" and env["SMTP_SSL"] == "false"


def test_up_refuses_an_unapproved_digest_and_creates_nothing(bootstrapped):
    shell = FakeShell()
    lab = make_lab(shell, verdict=trust.Verdict(False, "no approval attestation", "approved"))
    assert lab.up("hello", DIGEST, yes=True) == 1
    assert any("REFUSED" in s and "approved" in s for s in lab.said)
    assert shell.calls == []
    assert not aws.state_path().exists()


def test_up_refuses_bad_digest_unknown_app_and_open_session(bootstrapped):
    shell = FakeShell()
    assert make_lab(shell).up("hello", "latest", yes=True) == 1
    assert make_lab(shell).up("nope", DIGEST, yes=True) == 1
    aws.write_json(aws.state_path(), {"app": "hello", "started_at": "x"})
    lab = make_lab(shell)
    assert lab.up("hello", DIGEST, yes=True) == 1
    assert any("not destroyed" in s for s in lab.said)
    assert shell.calls == []


def test_up_needs_a_typed_yes(bootstrapped):
    shell = FakeShell()
    lab = make_lab(shell, answers=["no"])
    assert lab.up("hello", DIGEST, yes=False) == 1
    assert shell.calls == []
    assert any("$" in s and "/hour" in s for s in lab.said)  # the cost was shown first


def test_up_happy_path_runs_migration_between_the_two_applies(bootstrapped):
    shell = FakeShell()
    lab = make_lab(shell)
    assert lab.up("hello", DIGEST, yes=True) == 0
    verbs = shell.terraform_verbs()
    assert verbs[0] == "init" and verbs.count("apply") == 2
    run_task = next(i for i, (argv, _) in enumerate(shell.calls) if argv[:3] == ["aws", "ecs", "run-task"])
    applies = [i for i, (argv, _) in enumerate(shell.calls) if (t := shell.tf_args(argv)) and t[0] == "apply"]
    assert applies[0] < run_task < applies[1]
    assert any(a.startswith("-target=aws_db_instance.lab") for argv, _ in shell.calls if (t := shell.tf_args(argv)) and t[0] == "apply" for a in t)
    state = aws.read_json(aws.state_path())
    assert state["status"] == "up" and state["hostname"] == "lab-hello.avkaiexplorer.com"


def test_image_and_secrets_reach_terraform_only_by_name(bootstrapped):
    shell = FakeShell(login=False)
    make_lab(shell).up("hello", DIGEST, yes=True)
    for argv, env in shell.calls:
        if shell.tf_args(argv) is None:
            continue
        joined = " ".join(argv)
        assert "cf-token" not in joined and "AKIATEST" not in joined and "SECRETVALUE123" not in joined and "tok" not in joined.split()
        assert env["TF_VAR_image"] == f"ghcr.io/avkexplorer/hello@{DIGEST}"
        assert env["CLOUDFLARE_API_TOKEN"] == "cf-token" and env["AWS_ACCESS_KEY_ID"] == "AKIATEST"


def test_failed_apply_keeps_the_session_record_so_down_is_required(bootstrapped):
    shell = FakeShell(fail_on="apply")
    lab = make_lab(shell)
    assert lab.up("hello", DIGEST, yes=True) == 1
    assert aws.state_path().exists()
    assert any("avk aws down" in s for s in lab.said)
    assert make_lab(FakeShell()).up("hello", DIGEST, yes=True) == 1  # refused until destroyed


def test_failed_migration_stops_before_the_service(bootstrapped):
    shell = FakeShell(task_exit=1)
    assert make_lab(shell).up("hello", DIGEST, yes=True) == 1
    assert shell.terraform_verbs().count("apply") == 1


def test_smoke_failure_is_reported_but_stack_is_left_for_the_owner(bootstrapped):
    shell = FakeShell()
    lab = make_lab(shell, http=lambda url: (503, ""))
    assert lab.up("hello", DIGEST, yes=True) == 1
    assert aws.read_json(aws.state_path())["status"] == "up"
    assert any("costing money" in s for s in lab.said)


def test_missing_bootstrap_is_a_clear_error():
    lab = make_lab(FakeShell())
    with pytest.raises(SystemExit, match="bootstrap"):
        lab.up("hello", DIGEST, yes=True)


def test_down_destroys_then_verifies_nothing_is_left(bootstrapped):
    aws.write_json(aws.state_path(), {"app": "hello", "digest": DIGEST, "hostname": "lab-hello.avkaiexplorer.com",
                                      "region": "us-east-1", "started_at": START.isoformat(), "status": "up"})
    kept = ["arn:aws:s3:::avk-lab-tfstate-123", "arn:aws:iam::123:role/avk-lab-deploy-hello"]
    shell = FakeShell(tagged=kept)
    lab = make_lab(shell)
    assert lab.down(yes=True) == 0
    assert "destroy" in shell.terraform_verbs()
    assert not aws.state_path().exists()
    assert any("3.0 h" in s for s in lab.said)


def test_down_fails_and_keeps_the_record_when_something_is_left(bootstrapped):
    aws.write_json(aws.state_path(), {"app": "hello", "digest": DIGEST, "hostname": "h", "region": "us-east-1",
                                      "started_at": START.isoformat(), "status": "up"})
    shell = FakeShell(tagged=["arn:aws:rds:us-east-1:123:db:avk-lab-hello"])
    lab = make_lab(shell)
    assert lab.down(yes=True) == 1
    assert aws.state_path().exists()
    assert any("avk-lab-hello" in s for s in lab.said)


def test_down_with_failed_destroy_keeps_the_record(bootstrapped):
    aws.write_json(aws.state_path(), {"app": "hello", "digest": DIGEST, "hostname": "h", "region": "us-east-1",
                                      "started_at": START.isoformat(), "status": "up"})
    lab = make_lab(FakeShell(fail_on="destroy"))
    assert lab.down(yes=True) == 1
    assert aws.state_path().exists()


def test_down_without_a_record_still_checks_for_strays():
    shell = FakeShell(tagged=["arn:aws:elasticloadbalancing:us-east-1:123:loadbalancer/app/avk-lab-hello/1"])
    assert make_lab(shell).down(yes=True) == 1
    assert make_lab(FakeShell()).down(yes=True) == 0


def test_down_asks_first(bootstrapped):
    aws.write_json(aws.state_path(), {"app": "hello", "digest": DIGEST, "hostname": "h", "region": "us-east-1",
                                      "started_at": START.isoformat(), "status": "up"})
    shell = FakeShell()
    assert make_lab(shell, answers=["no"]).down(yes=False) == 1
    assert shell.terraform_verbs() == []


def test_status_without_a_session_and_with_one(bootstrapped):
    lab = make_lab(FakeShell())
    assert lab.status() == 0 and any("no lab session" in s for s in lab.said)
    aws.write_json(aws.state_path(), {"app": "hello", "digest": DIGEST, "hostname": "lab-hello.avkaiexplorer.com",
                                      "region": "us-east-1", "started_at": START.isoformat(), "status": "up"})
    lab = make_lab(FakeShell(tagged=["arn:aws:ecs:us-east-1:123:cluster/avk-lab-hello"]))
    assert lab.status() == 0
    text = "\n".join(lab.said)
    assert "3.0 h ago" in text and "/hour" in text and "cluster/avk-lab-hello" in text


def test_cost_reports_month_to_date():
    lab = make_lab(FakeShell())
    assert lab.cost() == 0
    assert any("$0.31" in s for s in lab.said)


def test_credentials_failure_is_explained():
    def broken(argv, env=None):
        return 255, "", "no credentials"
    lab = make_lab(FakeShell())
    lab.shell = broken
    with pytest.raises(SystemExit, match="aws login --profile avk"):
        lab.credentials()


def test_bootstrap_plan_does_not_apply_and_apply_saves_outputs():
    shell = FakeShell()
    lab = make_lab(shell)
    assert lab.bootstrap(apply=False) == 0
    assert "apply" not in shell.terraform_verbs() and not aws.bootstrap_path().exists()
    shell = FakeShell()
    assert make_lab(shell).bootstrap(apply=True) == 0
    assert aws.read_json(aws.bootstrap_path())["bucket"] == "avk-lab-tfstate-123"


def test_login_profile_gives_terraform_the_session_not_a_copy_of_the_keys(bootstrapped):
    shell = FakeShell()
    assert make_lab(shell).up("hello", DIGEST, yes=True) == 0
    runs = [(argv, env) for argv, env in shell.calls if shell.tf_args(argv) is not None]
    for argv, env in runs:
        joined = " ".join(argv)
        assert env["AWS_PROFILE"] == "avk" and "AWS_PROFILE" in argv and "AWS_ACCESS_KEY_ID" not in env
        assert env["TF_VAR_account_id"] == "123456789012"
        assert ":/root/.aws/config:ro" in joined and joined.count(":/root/.aws/login") == 1
        assert "credentials" not in joined
    assert not any(argv[:3] == ["aws", "configure", "export-credentials"] for argv, _ in shell.calls)
    conf = (config.avk_home() / "state" / "aws-container-config").read_text(encoding="utf-8")
    assert conf.startswith("[profile avk]") and "default" not in conf


@pytest.mark.parametrize("action", [lambda lab: lab.bootstrap(apply=True), lambda lab: lab.up("hello", DIGEST, yes=True),
                                    lambda lab: lab.down(yes=True), lambda lab: lab.cost()])
def test_the_wrong_account_is_refused_before_anything_happens(bootstrapped, action):
    shell = FakeShell(account="999999999999")
    with pytest.raises(SystemExit, match="Nothing was done"):
        action(make_lab(shell))
    assert [argv[:3] for argv, _ in shell.calls] == [["aws", "sts", "get-caller-identity"]]
    assert not aws.state_path().exists()


def test_every_aws_call_names_the_profile(bootstrapped):
    shell = FakeShell()
    make_lab(shell).up("hello", DIGEST, yes=True)
    assert all("--profile" in argv and argv[argv.index("--profile") + 1] == "avk" for argv, _ in shell.calls if argv[0] == "aws")


def test_without_a_lab_account_file_nothing_runs():
    aws.account_path().unlink()
    shell = FakeShell()
    with pytest.raises(SystemExit, match="write the lab account"):
        make_lab(shell).bootstrap(apply=False)
    assert shell.calls == []


def test_a_bootstrap_record_from_another_account_is_refused():
    aws.write_json(aws.bootstrap_path(), {"bucket": "avk-lab-tfstate-old", "account_id": "999999999999"})
    with pytest.raises(SystemExit, match="another account"):
        make_lab(FakeShell()).up("hello", DIGEST, yes=True)


def test_first_apply_creates_everything_the_migration_needs():
    tf = "".join(f.read_text(encoding="utf-8") for f in (config.REPO_ROOT / "infra" / "aws-lab" / "session").glob("*.tf"))
    for target in aws.DATA_TARGETS:
        kind, name = target.split(".")
        assert f'resource "{kind}" "{name}"' in tf, target
    assert "aws_secretsmanager_secret_version.db" in aws.DATA_TARGETS
    assert "aws_vpc_security_group_ingress_rule.db_from_task" in aws.DATA_TARGETS


def test_a_task_that_never_started_shows_the_reason(bootstrapped):
    lab = make_lab(FakeShell(task_exit=None, stopped_reason="ResourceInitializationError: no secret value"))
    assert lab.up("hello", DIGEST, yes=True) == 1
    assert any("AWS says: ResourceInitializationError" in s for s in lab.said)


def test_deleted_records_in_the_tag_list_are_not_leftovers():
    base = "arn:aws:ecs:us-east-1:123456789012:"
    ghosts = [base + "cluster/avk-lab-hello", base + "task-definition/avk-lab-hello-migrate:1",
              "arn:aws:ec2:us-east-1:123456789012:security-group-rule/sgr-1"]

    class Ghosts(FakeShell):
        def __call__(self, argv, env=None):
            if argv[:3] == ["aws", "ecs", "describe-clusters"]:
                return 0, json.dumps({"clusters": [{"status": "INACTIVE"}]}), ""
            if argv[:3] == ["aws", "ecs", "describe-task-definition"]:
                return 0, json.dumps({"taskDefinition": {"status": "INACTIVE"}}), ""
            if argv[:3] == ["aws", "ec2", "describe-security-group-rules"]:
                return 254, "", "An error occurred (InvalidSecurityGroupRuleId.NotFound)"
            return super().__call__(argv, env)

    assert make_lab(Ghosts(tagged=ghosts)).down(yes=True) == 0


@pytest.mark.parametrize("arn, answer", [
    ("arn:aws:ecs:us-east-1:123456789012:cluster/avk-lab-hello", (0, '{"clusters": [{"status": "ACTIVE"}]}', "")),
    ("arn:aws:ecs:us-east-1:123456789012:cluster/avk-lab-hello", (255, "", "AccessDenied")),
    ("arn:aws:ec2:us-east-1:123456789012:security-group-rule/sgr-1", (254, "", "UnauthorizedOperation")),
    ("arn:aws:ec2:us-east-1:123456789012:security-group-rule/sgr-1", (0, "{}", "")),
])
def test_a_resource_that_is_not_clearly_gone_still_counts(arn, answer):
    class Alive(FakeShell):
        def __call__(self, argv, env=None):
            if argv[:2] in (["aws", "ecs"], ["aws", "ec2"]):
                return answer
            return super().__call__(argv, env)

    assert make_lab(Alive(tagged=[arn])).down(yes=True) == 1
