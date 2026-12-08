"""Entry point: `python -m avk <command>`."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import ssl
import sys

from avk import __version__, alerts, auth, aws, backup, config, dbadmin, doctor, dockerwatch, health, landing, legal, logs, mail, newapp, obs, prod, secretgen, stg, tf, truststore
from avk.deployer import agent


def cmd_validate(_args) -> int:
    try:
        platform = config.load()
    except Exception as exc:  # noqa: BLE001 - surface any parse problem to the user
        print(f"fail  {config.PLATFORM_FILE.name}: {exc}")
        return 1
    errors, warnings = config.validate(platform)
    for w in warnings:
        print(f"warn  {w}")
    for e in errors:
        print(f"fail  {e}")
    if errors:
        return 1
    print(f"ok    {config.PLATFORM_FILE.name}: {len(platform.apps)} app(s), domain {platform.domain}")
    return 0


def cmd_certs_refresh(_args) -> int:
    """Export the Windows trusted roots (incl. Norton's) to a PEM for tools and containers."""
    pem = config.avk_home() / "certs" / "host-roots.pem"
    pem.parent.mkdir(parents=True, exist_ok=True)
    count = truststore.export_roots(pem)
    print(f"ok    wrote {count} certificates to {pem}")
    store = pem.with_name("host-truststore.p12")
    imported, skipped = truststore.build(pem, store)
    print(f"ok    Java truststore {store} ({imported} certificates, {skipped} skipped)")
    return 0


def _log(event: str, **fields) -> None:
    logs = config.avk_home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    line = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "event": event, **fields}
    with (logs / "avk.log").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="avk", description="AVK app platform tool")
    p.add_argument("--version", action="version", version=f"avk {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check this PC is ready").set_defaults(func=doctor.main)
    sub.add_parser("validate", help="check platform.yaml").set_defaults(func=cmd_validate)

    certs = sub.add_parser("certs", help="CA bundle for tools behind Norton").add_subparsers(dest="action", required=True)
    certs.add_parser("refresh").set_defaults(func=cmd_certs_refresh)

    tfp = sub.add_parser("tf", help="Terraform (in Docker) for the Cloudflare edge")
    tfp.add_argument("action", choices=["init", "validate", "fmt", "plan", "apply", "output"])
    tfp.add_argument("--yes", action="store_true", help="apply: confirm the reviewed saved plan")
    tfp.set_defaults(func=tf.main)

    prodp = sub.add_parser("prod", help="prod stack (tunnel + Traefik)").add_subparsers(dest="action", required=True)
    for action in ("up", "down", "status"):
        prodp.add_parser(action).set_defaults(func=prod.main)

    secp = sub.add_parser("secrets", help="generate credentials outside git (values are never printed)").add_subparsers(dest="action", required=True)
    secp.add_parser("platform", help="platform's own secrets (database admin, backup password)").set_defaults(func=secretgen.main)
    sinit = secp.add_parser("init", help="an app's secret files for one environment")
    sinit.add_argument("app")
    sinit.add_argument("--env", choices=["stg", "prod"], required=True)
    sinit.add_argument("--rotate", action="append", choices=["runtime", "migrator", "ro"], help="replace that password")
    sinit.set_defaults(func=secretgen.main)

    dbp = sub.add_parser("db", help="app databases and roles").add_subparsers(dest="action", required=True)
    dcreate = dbp.add_parser("create", help="create the database and its three least-privilege roles")
    dcreate.add_argument("app")
    dcreate.add_argument("--env", choices=["stg", "prod"], required=True)
    dcreate.set_defaults(func=dbadmin.main)

    alp = sub.add_parser("alert", help="email the owner (same subject at most once an hour unless --force)")
    alp.add_argument("subject")
    alp.add_argument("body", nargs="?", default="")
    alp.add_argument("--key", help="repeat-limit key (default: the subject without numbers)")
    alp.add_argument("--force", action="store_true", help="send even if the same alert went out within the hour")
    alp.set_defaults(func=alerts.main)
    obsp = sub.add_parser("obs", help="dashboards, metrics and log search for prod, on demand (Grafana on 127.0.0.1:4950)").add_subparsers(dest="action", required=True)
    for action in ("up", "down", "status", "refresh"):
        obsp.add_parser(action).set_defaults(func=obs.main)
    lgp = sub.add_parser("logs", help="an app's JSON log lines, optionally for one request id")
    lgp.add_argument("app")
    lgp.add_argument("--env", choices=["prod", "stg"], default="prod")
    lgp.add_argument("--since", default="15m", help="30s, 15m, 2h, 1d (default 15m)")
    lgp.add_argument("--request-id", help="only lines of this request (the X-Request-Id response header)")
    lgp.add_argument("--tail", type=int, default=200, help="at most this many lines per container (0 = all)")
    lgp.set_defaults(func=logs.main)
    sub.add_parser("health", help="run the local health checks now (disks, backup drive, containers); emails problems like the 5-minute task").set_defaults(func=health.main)
    sub.add_parser("docker-watch", help="start Docker Desktop if it stopped (called by the deploy-agent task)").set_defaults(func=dockerwatch.main)
    sub.add_parser("deploy-agent", help="poll GitHub once and deploy any approved release").set_defaults(func=agent.cmd_agent)
    depp = sub.add_parser("deploy", help="deploy an app now (same trust checks and smoke tests as the agent)")
    depp.add_argument("app")
    depp.add_argument("--digest", help="deploy this exact digest (still must be signed and approved)")
    depp.add_argument("--force", action="store_true", help="redeploy the live digest into fresh containers (after rotating a secret)")
    depp.set_defaults(func=agent.cmd_deploy)
    rbp = sub.add_parser("rollback", help="return an app to its previous digest (all trust checks run again)")
    rbp.add_argument("app")
    rbp.set_defaults(func=agent.cmd_rollback)

    bkp = sub.add_parser("backup", help="encrypted backups (external drive + off-site) and restore tests").add_subparsers(dest="action", required=True)
    bkp.add_parser("run", help="back up prod databases, secrets, tfstate and state").set_defaults(func=backup.main)
    bkp.add_parser("verify", help="restic check, then restore into a throwaway Postgres and compare row counts").set_defaults(func=backup.main)
    brs = bkp.add_parser("restore", help="restore one app's database from a backup")
    brs.add_argument("app")
    brs.add_argument("--from", dest="source", choices=["local", "offsite"], required=True)
    brs.add_argument("--to", choices=["scratch", "prod"], required=True)
    brs.add_argument("--confirm", help='typed confirmation for --to prod: "restore <app> to prod"')
    brs.set_defaults(func=backup.main)

    landp = sub.add_parser("landing", help="apex/status placeholder pages on Cloudflare Pages").add_subparsers(dest="action", required=True)
    landp.add_parser("deploy").set_defaults(func=landing.main)

    legalp = sub.add_parser("legal", help="policy pages from shared templates (a draft, not legal advice)").add_subparsers(dest="action", required=True)
    lrender = legalp.add_parser("render", help="write the pages into the app repo (idempotent)")
    lrender.add_argument("app")
    lrender.add_argument("--check", action="store_true", help="exit 1 if the pages are stale, or [TO COMPLETE] remains for a live app")
    lrender.set_defaults(func=legal.main)
    lsmtp = legalp.add_parser("smtp", help="add the contact-form mail settings to an app's runtime secrets (never printed)")
    lsmtp.add_argument("app")
    lsmtp.add_argument("--env", choices=["stg", "prod"], required=True)
    lsmtp.set_defaults(func=legal.smtp)

    mailp = sub.add_parser("mail", help="business email DNS checks").add_subparsers(dest="action", required=True)
    mailp.add_parser("check").set_defaults(func=mail.main)
    tsp = mailp.add_parser("test-send", help="send ONE real test email (needs --yes)")
    tsp.add_argument("--to", required=True)
    tsp.add_argument("--yes", action="store_true")
    tsp.set_defaults(func=mail.test_send)

    stgp = sub.add_parser("stg", help="stg stack on 127.0.0.1 (pg-stg, Mailpit, index, apps)").add_subparsers(dest="action", required=True)
    for action in ("up", "down", "status"):
        a = stgp.add_parser(action)
        a.add_argument("app", nargs="?")
        if action == "up":
            a.add_argument("--build", action="store_true", help="rebuild the app from its sibling folder")
            a.add_argument("--digest", help="run a published image by digest instead of a local build")
        a.set_defaults(func=stg.main)

    authp = sub.add_parser("auth", help="shared Keycloak login (image, database, realm, clients)").add_subparsers(dest="action", required=True)
    authp.add_parser("build", help="build the local Keycloak image").set_defaults(func=auth.main)
    ainit = authp.add_parser("init", help="Keycloak secrets and database for one environment")
    ainit.add_argument("--env", choices=["stg", "prod"], required=True)
    ainit.set_defaults(func=auth.main)
    aapply = authp.add_parser("apply", help="apply the realm file to the running Keycloak (idempotent)")
    aapply.add_argument("--env", choices=["stg", "prod"], required=True)
    aapply.add_argument("--refresh-secrets", action="store_true", help="also re-send the SMTP password (after rotating the mail key)")
    aapply.set_defaults(func=auth.main)
    atest = authp.add_parser("test", help="browser tests of the login (stg only: they create and delete users)")
    atest.add_argument("--env", choices=["stg"], default="stg")
    atest.set_defaults(func=auth.main)
    aclient = authp.add_parser("client", help="create or update an app's login client and write its secret")
    aclient.add_argument("app")
    aclient.add_argument("--env", choices=["stg", "prod"], required=True)
    aclient.add_argument("--rotate", action="store_true", help="issue a new client secret")
    aclient.set_defaults(func=auth.main)

    acd = authp.add_parser("client-delete", help="delete an app's login client (used by retire-app)")
    acd.add_argument("app")
    acd.add_argument("--env", choices=["stg", "prod"], required=True)
    acd.set_defaults(func=auth.main)

    nap = sub.add_parser("new-app", help="onboard an app: repo, pipeline, DNS, database, login, policy pages, stg (re-runnable)")
    nap.add_argument("name")
    nap.add_argument("--type", choices=sorted(config.APP_TYPES), default="web")
    nap.add_argument("--no-auth", action="store_true", help="no login (every path public)")
    nap.add_argument("--no-db", action="store_true", help="no database")
    nap.add_argument("--site", help="static apps: the folder with the pages ('.' = the repository root); detected if omitted")
    nap.add_argument("--update-template", action="store_true", help="overwrite files that differ from the template (default: report them)")
    nap.add_argument("--yes", action="store_true", help="you have read the plan (see --dry-run): do all the outward-facing steps")
    nap.add_argument("--dry-run", action="store_true", help="print the plan and the confirmations it needs; change nothing")
    nap.set_defaults(func=newapp.main_new)
    rap = sub.add_parser("retire-app", help="DESTRUCTIVE: remove an app from prod and stg, archive its repo (databases are kept)")
    rap.add_argument("name")
    rap.add_argument("--confirm", help='type "retire <name>" to go ahead')
    rap.set_defaults(func=newapp.main_retire)

    awsp = sub.add_parser("aws", help="Phase 9 AWS lab: deploy an approved image to ECS + RDS + ALB for a session, then destroy it").add_subparsers(dest="action", required=True)

    def aws_common(a):
        a.add_argument("--region", default="us-east-1")
        a.add_argument("--profile", help="AWS CLI profile (default: the one in AVK_HOME/state/aws-lab-config.json)")
        a.set_defaults(func=aws.main)

    awb = awsp.add_parser("bootstrap", help="the kept stack: GitHub OIDC provider, deploy roles, Terraform state bucket (plan only without --apply)")
    awb.add_argument("--apply", action="store_true")
    aws_common(awb)
    awu = awsp.add_parser("up", help="START A SESSION (costs money until `down`): trust checks, then Terraform, migrations, smoke checks")
    awu.add_argument("--app", required=True)
    awu.add_argument("--digest", required=True, help="sha256:... of an approved release")
    awu.add_argument("--yes", action="store_true", help="you have read the cost and want this session")
    awu.add_argument("--hours", type=int, default=4, help="expected length, only for the cost shown")
    aws_common(awu)
    aws_common(awsp.add_parser("status", help="what is up, for how long, the estimated cost so far"))
    awd = awsp.add_parser("down", help="destroy the session, then fail if anything tagged project=avk-lab is left")
    awd.add_argument("--yes", action="store_true")
    aws_common(awd)
    aws_common(awsp.add_parser("cost", help="Cost Explorer, month to date, tag project=avk-lab"))

    seedp = sub.add_parser("seed", help="load synthetic data into stg (never prod)")
    seedp.add_argument("app")
    seedp.add_argument("--env", default="stg")
    seedp.set_defaults(func=stg.seed)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
