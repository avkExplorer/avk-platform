"""Phase 9: the AWS lab. The same signed image that runs on this PC is deployed on demand to a production-shaped AWS stack
(ECS Fargate, RDS, ALB, Secrets Manager), checked, and destroyed the same day.

  avk aws bootstrap [--apply]            the kept stack: GitHub OIDC provider, deploy roles, Terraform state bucket (cents per month)
  avk aws up --app A --digest D          trust checks -> Terraform apply -> migrations -> smoke checks. Each session needs a yes.
  avk aws status                         what is up, for how long, the estimated cost so far
  avk aws down                           destroy, then fail if anything tagged project=avk-lab is left (besides the kept bootstrap)
  avk aws cost                           Cost Explorer, this month, for project=avk-lab

Safety rules (specs/phase-9-aws-lab.md): never a NAT gateway, never Multi-AZ, everything tagged, `up` refuses while a previous
session is not destroyed, and the trust chain of the PC (registered + signed + approved + same digest) runs BEFORE Terraform.
Which account: AVK_HOME/state/aws-lab-config.json holds {"profile": "avk", "account_id": "..."} (not in the repo). Every
command checks that the profile really is that account before it talks to AWS, and Terraform checks it again
(allowed_account_ids).

Credentials: with an `aws login` profile the Terraform container gets a one-profile config plus the login cache, so it can renew
the 15-minute credentials itself during a long apply. With any other profile the credentials from `aws configure
export-credentials` are passed by name. No key is written to disk or to GitHub.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import yaml

from avk import config
from avk.deployer import trust

TF_IMAGE = "hashicorp/terraform:1.17.1"
DEFAULT_REGION = "us-east-1"
TAG_KEY, TAG_VALUE = "project", "avk-lab"

# Hourly cost estimate for ONE app (us-east-1, on-demand, verified 2026-11-30 against AWS price pages and third-party trackers;
# see BUDGET.md). Fargate x86 0.25 vCPU + 0.5 GB, ALB + a typical LCU, RDS db.t4g.micro + 20 GB gp3, 3 public IPv4 (2 ALB + 1 task).
HOURLY = {
    "Fargate task (0.25 vCPU, 0.5 GB)": 0.0123,
    "Application Load Balancer (+ about 1 LCU)": 0.0225 + 0.008,
    "RDS db.t4g.micro": 0.016,
    "RDS storage 20 GB gp3": 0.003,
    "Public IPv4 addresses (3)": 0.015,
}

# Kept on purpose by the bootstrap stack; the leftover check ignores them.
KEPT = (re.compile(r":s3:::avk-lab-tfstate-"), re.compile(r":role/avk-lab-deploy-"), re.compile(r":oidc-provider/"))

# Resources a first targeted apply creates, so the migration task has a database, an image config and a network path.
DATA_TARGETS = (
    "aws_db_instance.lab", "aws_ecs_task_definition.migrate", "aws_ecs_cluster.lab",
    "aws_vpc_security_group_egress_rule.task_out", "aws_route_table_association.public",
    "aws_iam_role_policy.exec_secret", "aws_iam_role_policy_attachment.exec",
    # Nothing else refers to these two, so a targeted apply would leave them out: the password itself and the way to the database.
    "aws_secretsmanager_secret_version.db", "aws_vpc_security_group_ingress_rule.db_from_task",
)

# Login and mail are not part of the lab: the lab proves the platform shape (image, database, load balancer, TLS), not Keycloak.
LAB_PLACEHOLDER = "lab-not-configured"


def hourly_estimate() -> float:
    return round(sum(HOURLY.values()), 4)


def home() -> Path:
    return config.avk_home()


def state_path() -> Path:
    return home() / "state" / "aws-lab.json"


def bootstrap_path() -> Path:
    return home() / "state" / "aws-lab-bootstrap.json"


def account_path() -> Path:
    return home() / "state" / "aws-lab-config.json"


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def lab_env(app_env_names: list[str], db_names: set[str] | None = None) -> dict[str, str]:
    """Environment for the lab container: the datasource values come from Terraform; every other name in avk.yaml gets a
    clearly fake placeholder, so the app starts without real login or mail secrets."""
    db_names = db_names or {"SPRING_DATASOURCE_URL", "SPRING_DATASOURCE_USERNAME", "SPRING_DATASOURCE_PASSWORD"}
    env: dict[str, str] = {}
    for name in app_env_names:
        if name in db_names:
            continue
        if name.endswith("_PORT"):
            env[name] = "25"
        elif name.endswith("_SSL"):
            env[name] = "false"
        else:
            env[name] = LAB_PLACEHOLDER
    return env


Shell = Callable[[list[str], dict[str, str] | None], tuple[int, str, str]]


def default_shell(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env={**os.environ, **(env or {})}, timeout=3600)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"


def default_http(url: str) -> tuple[int, str]:
    roots = home() / "certs" / "host-roots.pem"
    ctx = ssl.create_default_context(cafile=str(roots)) if roots.is_file() else ssl.create_default_context()
    try:
        with urllib.request.urlopen(url, timeout=15, context=ctx) as r:
            return r.status, r.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, OSError, TimeoutError, ssl.SSLError):
        return 0, ""


@dataclass
class Lab:
    platform: config.Platform
    region: str = DEFAULT_REGION
    profile: str | None = None
    shell: Shell = default_shell
    http: Callable[[str], tuple[int, str]] = default_http
    trust_check: Callable = trust.check
    contract_loader: Callable[[str], dict] | None = None
    say: Callable[[str], None] = print
    ask: Callable[[str], str] = input
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    secrets_loader: Callable[[], dict[str, str]] | None = None
    login_cache: Path = field(default_factory=lambda: Path.home() / ".aws" / "login")
    notes: list[str] = field(default_factory=list)
    account: str = ""  # set once the profile has been checked against account_path()

    # ---- AWS plumbing -------------------------------------------------------------------------------------------------

    def aws_env(self) -> dict[str, str]:
        env = {"AWS_DEFAULT_REGION": self.region, "AWS_PAGER": ""}
        roots = home() / "certs" / "host-roots.pem"
        if roots.is_file():
            env["AWS_CA_BUNDLE"] = str(roots)  # Norton re-signs TLS on this PC
        return env

    def verify_account(self) -> str:
        """Refuse to talk to AWS unless the configured profile is the configured lab account. There is no fallback to the
        CLI's default profile."""
        if self.account:
            return self.account
        conf = read_json(account_path()) or {}
        expected = str(conf.get("account_id") or "")
        if not re.fullmatch(r"\d{12}", expected):
            raise SystemExit(f'fail  write the lab account to {account_path()}: {{"profile": "avk", "account_id": "<12 digits>"}}')
        self.profile = self.profile or str(conf.get("profile") or "avk")
        code, out, err = self.shell(["aws", "sts", "get-caller-identity", "--profile", self.profile, "--region", self.region,
                                     "--output", "json"], self.aws_env())
        if code != 0:
            raise SystemExit(f"fail  cannot sign in to AWS ({(err or out).strip()[:160]}). Run: aws login --profile {self.profile}")
        actual = str(json.loads(out).get("Account", ""))
        if actual != expected:
            raise SystemExit(f"fail  profile '{self.profile}' is account {actual or '?'}, but the lab account is {expected}. Nothing was done.")
        self.account = expected
        return expected

    def aws(self, *args: str) -> tuple[int, str, str]:
        self.verify_account()
        return self.shell(["aws", *args, "--region", self.region, "--output", "json", "--profile", self.profile], self.aws_env())

    def credentials(self) -> tuple[dict[str, str], list[str]]:
        """(environment, docker volume arguments) that give the Terraform container this profile's credentials."""
        self.verify_account()
        code, out, _ = self.shell(["aws", "configure", "get", "login_session", "--profile", self.profile], self.aws_env())
        session = out.strip()
        if code == 0 and session:
            # `aws login`: hand over only this profile (never ~/.aws/credentials) and the login cache, writable for renewal.
            conf = home() / "state" / "aws-container-config"
            conf.parent.mkdir(parents=True, exist_ok=True)
            conf.write_text(f"[profile {self.profile}]\nlogin_session = {session}\nregion = {self.region}\n", encoding="utf-8", newline="\n")
            volumes = ["-v", f"{conf}:/root/.aws/config:ro", "-v", f"{self.login_cache}:/root/.aws/login"]
            return {"AWS_PROFILE": self.profile, "AWS_DEFAULT_REGION": self.region}, volumes
        code, out, err = self.shell(["aws", "configure", "export-credentials", "--format", "process", "--profile", self.profile], self.aws_env())
        if code != 0:
            raise SystemExit(f"fail  cannot read AWS credentials ({(err or out).strip()[:160]}). Run: aws login --profile {self.profile}")
        data = json.loads(out)
        env = {"AWS_ACCESS_KEY_ID": data["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": data["SecretAccessKey"], "AWS_DEFAULT_REGION": self.region}
        if data.get("SessionToken"):
            env["AWS_SESSION_TOKEN"] = data["SessionToken"]
        return env, []

    def terraform(self, stack: str, tf_args: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
        """Run Terraform in Docker for infra/aws-lab/<stack>. Values go in by NAME (-e NAME), never on the command line."""
        creds, volumes = self.credentials()
        env = {**creds, "TF_VAR_account_id": self.account, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "SSL_CERT_FILE": "/certs/host-roots.pem",
               "TF_DATA_DIR": f"/state/.terraform-aws-{stack}", "TF_PLUGIN_CACHE_DIR": "/state/plugin-cache", **(extra_env or {})}
        (home() / "tfstate" / "plugin-cache").mkdir(parents=True, exist_ok=True)
        argv = ["docker", "run", "--rm", "-i", "-v", f"{config.REPO_ROOT}:/repo", "-v", f"{home() / 'tfstate'}:/state",
                "-v", f"{home() / 'certs' / 'host-roots.pem'}:/certs/host-roots.pem:ro", *volumes, "-w", f"/repo/infra/aws-lab/{stack}"]
        for name in env:
            argv += ["-e", name]
        return self.shell([*argv, TF_IMAGE, *tf_args], env)

    # ---- bootstrap ----------------------------------------------------------------------------------------------------

    def bootstrap(self, apply: bool) -> int:
        apps = [str(a["name"]) for a in self.platform.apps if str(a.get("name")) == "hello" or a.get("lab")] or ["hello"]
        tfvars = {"TF_VAR_region": self.region, "TF_VAR_github_owner": self.platform.github_owner, "TF_VAR_apps": json.dumps(apps)}
        code, out, err = self.terraform("bootstrap", ["init", "-no-color", "-upgrade=false"], tfvars)
        if code != 0:
            self.say(out + err)
            return code
        if not apply:
            code, out, err = self.terraform("bootstrap", ["plan", "-no-color", "-detailed-exitcode"], tfvars)
            self.say(out + err)
            self.say("\nnothing changed (plan only). Add --apply to create the kept resources: OIDC provider, deploy roles, state bucket.")
            return 0 if code in (0, 2) else code
        code, out, err = self.terraform("bootstrap", ["apply", "-no-color", "-auto-approve"], tfvars)
        self.say(out + err)
        if code != 0:
            return code
        code, out, err = self.terraform("bootstrap", ["output", "-json"], tfvars)
        if code != 0:
            self.say(out + err)
            return code
        outputs = json.loads(out)
        write_json(bootstrap_path(), {"bucket": outputs["state_bucket"]["value"], "account_id": outputs["account_id"]["value"],
                                      "region": self.region, "deploy_roles": outputs["deploy_role_arns"]["value"]})
        self.say(f"ok    bootstrap applied; state bucket {outputs['state_bucket']['value']}")
        return 0

    # ---- up -----------------------------------------------------------------------------------------------------------

    def cost_banner(self, hours: int = 4) -> str:
        per = hourly_estimate()
        lines = [f"  {name:<44} ${price:.4f}/hour" for name, price in HOURLY.items()]
        return "\n".join(lines) + f"\n  {'Estimated total':<44} ${per:.3f}/hour  (about ${per * hours:.2f} for {hours} hours)"

    def backend_args(self) -> list[str]:
        b = read_json(bootstrap_path())
        if not b:
            raise SystemExit("fail  the bootstrap stack is not applied: run `avk aws bootstrap --apply` first")
        if b.get("account_id") != self.verify_account():
            raise SystemExit(f"fail  {bootstrap_path()} belongs to another account: run `avk aws bootstrap --apply` again")
        return ["-no-color", "-reconfigure", f"-backend-config=bucket={b['bucket']}", f"-backend-config=region={self.region}"]

    def session_env(self, app: str, image: str, hostname: str, env: dict[str, str], migrate: list[str], container: dict) -> dict[str, str]:
        secrets = self.secrets_loader() if self.secrets_loader else __import__("avk.tf", fromlist=["load_secrets"]).load_secrets()
        return {
            "CLOUDFLARE_API_TOKEN": secrets["CLOUDFLARE_API_TOKEN"], "TF_VAR_zone_id": secrets["CLOUDFLARE_ZONE_ID"],
            "TF_VAR_region": self.region, "TF_VAR_app": app, "TF_VAR_image": image, "TF_VAR_hostname": hostname,
            "TF_VAR_container_port": str(container["port"]), "TF_VAR_health_path": container["health"]["ready"],
            "TF_VAR_app_env": json.dumps(env), "TF_VAR_migrate_command": json.dumps(migrate),
        }

    def load_contract(self, app: str) -> dict:
        if self.contract_loader:
            return self.contract_loader(app)
        from avk import stg
        return stg.contract(app)

    def up(self, app: str, digest: str, yes: bool, hours: int = 4) -> int:
        if state_path().is_file():
            prev = read_json(state_path()) or {}
            self.say(f"fail  a previous session ({prev.get('app', '?')}, started {prev.get('started_at', '?')}) was not destroyed. Run `avk aws down` first.")
            return 1
        if not trust.DIGEST_RE.match(digest or ""):
            self.say("fail  --digest must look like sha256:<64 hex digits>")
            return 1
        names = {str(a.get("name")) for a in self.platform.apps}
        if app not in names:
            self.say(f"fail  '{app}' is not registered in platform.yaml")
            return 1

        # 1. The trust chain of the PC, unchanged: registered, signed build, owner approval, then (here) the digest is what Terraform gets.
        image = trust.expected_image(self.platform.github_owner, app)
        verdict = self.trust_check(self.platform.raw, self.platform.github_owner, trust.Trigger(app=app, image=image, digest=digest, source="aws-lab"))
        if not verdict.ok:
            self.say(f"REFUSED  trust check '{verdict.check}' failed: {verdict.reason}")
            return 1
        self.say(f"ok    trust checks passed for {image}@{digest[:19]}...")

        # 2. A separate yes for every session, with the cost in front of the owner.
        hostname = f"lab-{app}.{self.platform.domain}"
        self.say(f"\nThis creates real AWS resources in {self.region} for https://{hostname}\n{self.cost_banner(hours)}\n"
                 "It keeps costing until you run `avk aws down`.")
        if not yes:
            if self.ask("Type yes to start this session: ").strip().lower() != "yes":
                self.say("cancelled; nothing was created")
                return 1

        self.verify_account()

        contract = self.load_contract(app)
        migrate = list((contract.get("migrations") or {}).get("command") or [])
        env = lab_env(list(contract.get("env") or []))
        tfenv = self.session_env(app, f"{image}@{digest}", hostname, env, migrate, contract)

        # From here on a half-built stack is possible, so the state file exists first: `up` then refuses until `down` has run.
        write_json(state_path(), {"app": app, "digest": digest, "hostname": hostname, "region": self.region,
                                  "started_at": self.now().isoformat(timespec="seconds"), "status": "creating"})
        code, out, err = self.terraform("session", ["init", *self.backend_args()], tfenv)
        if code != 0:
            return self.failed("terraform init", out + err)

        if migrate:
            target = [f"-target={t}" for t in DATA_TARGETS]
            code, out, err = self.terraform("session", ["apply", "-no-color", "-auto-approve", *target], tfenv)
            if code != 0:
                return self.failed("terraform apply (database)", out + err)
            rc = self.run_migration(tfenv)
            if rc != 0:
                return self.failed("migration", "the migration task failed; see CloudWatch group /avk-lab/" + app)

        code, out, err = self.terraform("session", ["apply", "-no-color", "-auto-approve"], tfenv)
        if code != 0:
            return self.failed("terraform apply", out + err)
        st = read_json(state_path()) or {}
        write_json(state_path(), {**st, "status": "up"})

        bad = self.smoke(hostname, contract)
        if bad:
            self.say(f"warn  {bad}\n      The stack is up and costing money. Look around, then run `avk aws down`.")
            return 1
        self.say(f"\nok    lab session is up: https://{hostname}\n      Estimated ${hourly_estimate():.3f}/hour. When you are done: python -m avk aws down")
        return 0

    def failed(self, step: str, detail: str) -> int:
        self.say(f"fail  {step}:\n{detail[-1500:]}\n      Some resources may exist. Run `avk aws down` to clean up.")
        return 1

    def terraform_outputs(self, tfenv: dict[str, str]) -> dict:
        code, out, _ = self.terraform("session", ["output", "-json", "-no-color"], tfenv)
        return json.loads(out) if code == 0 and out.strip().startswith("{") else {}

    def run_migration(self, tfenv: dict[str, str]) -> int:
        o = self.terraform_outputs(tfenv)
        try:
            cluster, taskdef = o["cluster"]["value"], o["migrate_task_definition"]["value"]
            subnets, sg = o["subnets"]["value"], o["task_security_group"]["value"]
        except KeyError:
            self.say("fail  Terraform did not report the migration task")
            return 1
        netcfg = f"awsvpcConfiguration={{subnets=[{','.join(subnets)}],securityGroups=[{sg}],assignPublicIp=ENABLED}}"
        code, out, err = self.aws("ecs", "run-task", "--cluster", cluster, "--task-definition", taskdef, "--launch-type", "FARGATE",
                                  "--network-configuration", netcfg)
        if code != 0:
            self.say(f"fail  run-task: {(err or out)[-300:]}")
            return 1
        arn = json.loads(out)["tasks"][0]["taskArn"]
        code, out, err = self.aws("ecs", "wait", "tasks-stopped", "--cluster", cluster, "--tasks", arn)
        code, out, err = self.aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", arn)
        task = json.loads(out)["tasks"][0] if code == 0 else {}
        exit_code = (task.get("containers") or [{}])[0].get("exitCode")
        self.say(f"{'ok  ' if exit_code == 0 else 'fail'}  migration task exit code {exit_code}")
        if exit_code != 0 and task.get("stoppedReason"):
            self.say(f"      AWS says: {task['stoppedReason'][:600]}")
        return 0 if exit_code == 0 else 1

    def smoke(self, hostname: str, contract: dict) -> str | None:
        """The avk.yaml smoke list against the public URL. DNS and the certificate can take a minute, so retry."""
        base = f"https://{hostname}"
        for item in contract.get("smoke") or []:
            ok = False
            for _ in range(24):
                status, body = self.http(base + item["path"])
                if status == item["expect"] and (not item.get("contains") or item["contains"] in body):
                    ok = True
                    break
                self.sleep(5)
            if not ok:
                return f"smoke check {item['path']} did not return {item['expect']} over valid TLS"
            self.say(f"ok    {base}{item['path']} -> {item['expect']}")
        return None

    # ---- status, down, cost -------------------------------------------------------------------------------------------

    def hours_up(self, started_at: str) -> float:
        return max(0.0, (self.now() - datetime.fromisoformat(started_at)).total_seconds() / 3600)

    def tagged_resources(self) -> tuple[list[str], str]:
        code, out, err = self.aws("resourcegroupstaggingapi", "get-resources", "--tag-filters", f"Key={TAG_KEY},Values={TAG_VALUE}")
        if code != 0:
            return [], (err or out).strip()[:200]
        arns = [r["ResourceARN"] for r in json.loads(out).get("ResourceTagMappingList", [])]
        return sorted(a for a in arns if not any(p.search(a) for p in KEPT) and not self.is_gone(a)), ""

    def is_gone(self, arn: str) -> bool:
        """The tag list keeps showing deleted things (ECS keeps INACTIVE records for free). Ask the service itself, and
        count a resource as gone only on a clear answer; anything else stays in the leftover list."""
        service, _, resource = arn.split(":", 5)[2], arn.split(":", 5)[4], arn.split(":", 5)[5]
        kind, _, rest = resource.partition("/")
        if service == "ec2" and kind == "security-group-rule":
            code, _, err = self.aws("ec2", "describe-security-group-rules", "--security-group-rule-ids", rest)
            return code != 0 and "InvalidSecurityGroupRuleId.NotFound" in err
        if service != "ecs":
            return False
        query = {"cluster": (["describe-clusters", "--clusters", arn], "clusters", "status", "INACTIVE"),
                 "task-definition": (["describe-task-definition", "--task-definition", arn], "taskDefinition", "status", "INACTIVE"),
                 "service": (["describe-services", "--cluster", rest.split("/")[0], "--services", arn], "services", "status", "INACTIVE"),
                 "task": (["describe-tasks", "--cluster", rest.split("/")[0], "--tasks", arn], "tasks", "lastStatus", "STOPPED")}.get(kind)
        if not query:
            return False
        args, key, field_name, dead = query
        code, out, _ = self.aws("ecs", *args)
        if code != 0:
            return False
        data = json.loads(out or "{}")
        found = data.get(key)
        item = found[0] if isinstance(found, list) and found else found
        if item:
            return item.get(field_name) in (dead, "DELETE_IN_PROGRESS")
        return any(f.get("reason") == "MISSING" for f in data.get("failures") or [])

    def status(self) -> int:
        st = read_json(state_path())
        if not st:
            self.say("no lab session recorded (nothing was started from this PC)")
            return 0
        hours = self.hours_up(st["started_at"])
        self.say(f"session   {st['app']} ({st['status']}) at https://{st['hostname']}\nstarted   {st['started_at']}  ({hours:.1f} h ago)\n"
                 f"estimate  ${hourly_estimate():.3f}/hour, about ${hourly_estimate() * hours:.2f} so far\n{self.cost_banner()}")
        arns, error = self.tagged_resources()
        self.say(f"\ntagged resources ({len(arns)}):" if not error else f"\ncould not list resources: {error}")
        for a in arns:
            self.say(f"  {a}")
        return 0

    def down(self, yes: bool) -> int:
        st = read_json(state_path())
        if not st:
            self.say("no session recorded; checking for stray resources anyway")
        elif not yes and self.ask(f"Destroy the {st['app']} lab session now? Type yes: ").strip().lower() != "yes":
            self.say("cancelled")
            return 1
        if st:
            contract = self.load_contract(st["app"]) if (self.contract_loader or self.has_local(st["app"])) else {"port": 8080, "health": {"ready": "/readyz"}}
            tfenv = self.session_env(st["app"], f"{trust.expected_image(self.platform.github_owner, st['app'])}@{st['digest']}", st["hostname"],
                                     lab_env(list(contract.get("env") or [])), list((contract.get("migrations") or {}).get("command") or []), contract)
            code, out, err = self.terraform("session", ["init", *self.backend_args()], tfenv)
            if code == 0:
                code, out, err = self.terraform("session", ["destroy", "-no-color", "-auto-approve"], tfenv)
            if code != 0:
                self.say(f"fail  terraform destroy:\n{(out + err)[-1500:]}\n      The session record is kept; fix the error and run `avk aws down` again.")
                return 1
            self.say("ok    terraform destroy finished")
        arns, error = self.tagged_resources()
        if error:
            self.say(f"fail  could not verify that nothing is left ({error}). Check the AWS console (tag project=avk-lab).")
            return 1
        if arns:
            self.say("fail  these resources are still tagged project=avk-lab:\n" + "\n".join(f"  {a}" for a in arns))
            return 1
        if st:
            state_path().unlink(missing_ok=True)
            hours = self.hours_up(st["started_at"])
            self.say(f"ok    nothing tagged project=avk-lab is left. Session lasted {hours:.1f} h, estimated ${hourly_estimate() * hours:.2f}.")
        else:
            self.say("ok    nothing tagged project=avk-lab is left")
        return 0

    def has_local(self, app: str) -> bool:
        try:
            from avk import stg
            return (stg.app_dir(app) / "avk.yaml").is_file()
        except Exception:
            return False

    def cost(self) -> int:
        today = self.now().date()
        start = today.replace(day=1)
        end = today + timedelta(days=1)  # the end date is exclusive, so tomorrow includes today
        flt = json.dumps({"Tags": {"Key": TAG_KEY, "Values": [TAG_VALUE]}})
        code, out, err = self.aws("ce", "get-cost-and-usage", "--time-period", f"Start={start.isoformat()},End={end.isoformat()}",
                                  "--granularity", "MONTHLY", "--metrics", "UnblendedCost", "--filter", flt)
        if code != 0:
            self.say(f"fail  Cost Explorer: {(err or out).strip()[:300]}")
            return 1
        total = sum(float(r["Total"]["UnblendedCost"]["Amount"]) for r in json.loads(out).get("ResultsByTime", []))
        self.say(f"month to date for {TAG_KEY}={TAG_VALUE}: ${total:.2f}\n"
                 "(Cost Explorer lags about a day, and the `project` tag must be activated as a cost allocation tag in Billing.)")
        return 0


# ---- CLI glue -----------------------------------------------------------------------------------------------------------

def make_lab(args) -> Lab:
    return Lab(platform=config.load(), region=getattr(args, "region", None) or DEFAULT_REGION, profile=getattr(args, "profile", None))


def main(args) -> int:
    lab = make_lab(args)
    action = args.action
    if action == "bootstrap":
        return lab.bootstrap(args.apply)
    if action == "up":
        return lab.up(args.app, args.digest, args.yes, args.hours)
    if action == "status":
        return lab.status()
    if action == "down":
        return lab.down(args.yes)
    if action == "cost":
        return lab.cost()
    raise SystemExit(f"unknown aws action {action}")
