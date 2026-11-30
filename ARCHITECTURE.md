# Architecture

Status: complete through Phase 8; the Phase 9 AWS lab is built (code only until the first session).

## The whole picture

```
  Developer                GitHub (free)                                Owner's PC (Windows 11, Docker Desktop)
  ---------   push/PR   +-------------------------------+            +-------------------------------------------------+
  app repo  ---------->  | app repo: ci.yml, release.yml  |            |  deploy agent (every 5 min, Task Scheduler)      |
                         |   calls avk-platform reusable  |            |    1 asks GitHub for approved deployments        |
                         |   workflows pinned to tag v2   |            |    2 verifies signature + approval (cosign)      |
                         |                                |            |    3 starts the new colour, smoke test, switch   |
                         |  gates: gitleaks, Trivy, Checkov|            |    4 rolls back on a failed smoke test           |
                         |  CodeQL, tests, ZAP, Playwright |            |                                                  |
                         |  + axe (WCAG 2.1 AA)           |            |  prod stack (no public ports)                    |
                         |         |                      |            |    cloudflared -> traefik -> hello / clickers /  |
                         |  build once, sign by digest    |            |                  pingpong / keycloak / ...       |
                         |  (identity A: release.yml@v2)  |            |  stg stack (127.0.0.1 only), Postgres, Mailpit   |
                         |         |                      |            |  obs stack (on demand): Prometheus, Loki, Grafana|
                         |  owner approves `prod`         |  digest    |                                                  |
                         |  (identity B: approve.yml@v2)  | ---------> |  C:\avk: secrets, state, tfstate, backups        |
                         +-------------------------------+            +----------------------+--------------------------+
                                                                                              | outbound only (tunnel)
  Browser ---> Cloudflare edge (DNS, TLS, WAF, rate limit) ------------------------------------+
               Pages: apex + status placeholders      Email Routing: support@, noreply@ (Resend sends)
               Better Stack: 3 monitors, 3 heartbeats, status page      R2: off-site restic backups
```

## Request path in prod

Browser -> Cloudflare edge (TLS, WAF, rate limit) -> tunnel -> `cloudflared` container -> `traefik` on the private
Docker network (routes by Host header) -> the app (blue or green colour). Nothing listens on the router and the home
IP is in no DNS record.

## Release path (the trust chain)

1. A PR runs `ci` (gates). Merging to `main` runs `release`: build the image once, push by digest, sign it keyless
   (identity A), attach an SBOM, start the exact digest in a throwaway ci stack (Playwright, axe, ZAP), verify the
   signature with the identity the deployer will use.
2. The `prod` environment waits for the owner. Approving signs that digest again (identity B, an attestation).
3. The deploy agent accepts an image only if both signatures carry exactly an identity from `signing.allowed_refs`
   in `platform.yaml` (today: the `v2` commit of the reusable workflows) and the app is registered. A GitHub
   Deployment event alone never starts a deploy.
4. Blue/green: start the idle colour, smoke test it, switch Traefik, stop the old colour. A failed smoke test leaves
   the old colour serving.

## What lives where

| Piece | Where | Notes |
|---|---|---|
| Public hosts (`<app>.avkaiexplorer.com`) | Tunnel to the PC | one DNS level only (free TLS certificate coverage) |
| Apex and `status.` placeholders | Cloudflare Pages (`avk-landing`) | stay up when the PC is off |
| Cloudflare config, mail aliases | `infra/terraform` | derived from `platform.yaml`; run in Docker via `avk tf` |
| Reusable workflows | `.github/workflows/` (tag `v2`) | apps call them at the commit SHA |
| App templates | `app-template/spring`, `app-template/static` | rendered by `avk new-app` (`cli/avk/template.py`) |
| Prod containers | `runtime/compose.prod.yaml` and per-app files | digest-pinned, read-only, no capabilities, memory limits |
| Shared login | Keycloak (`auth.avkaiexplorer.com`) | admin paths blocked on the public host |
| Secrets and Terraform state | `%AVK_HOME%` outside the repo | never committed |
| App registry | `platform.yaml` | adding an app adds its DNS record, tunnel route and `support-<app>@` alias |
| Onboarding state | `%AVK_HOME%\state\newapp\<name>.json` | makes `avk new-app` safe to re-run |

## App types

| Type | Image | Has |
|---|---|---|
| `web` (Spring) | Java 21 | pages, login (optional), database (optional), contact form, legal pages |
| `api` (Spring) | Java 21 | JSON API, JWT resource server (optional login), database (optional) |
| `static` | unprivileged nginx | files as they are, CSP and security headers, request ids, JSON logs, legal footer |

## Onboarding and retirement

`avk new-app <name> [--type web|api|static] [--no-auth] [--no-db]` plans every step, asks one confirmation, then
runs idempotent steps (repo, files, secrets, database, login client, mail alias, DNS via Terraform, stg, Wall).
`avk retire-app <name>` takes a final backup, needs the typed words `retire <name>`, archives the repo and keeps
databases and secrets. See `RUNBOOK.md` ("Add an app").

## Local vs AWS: what maps to what

The AWS lab (`infra/aws-lab/`, `avk aws`) runs the SAME signed image in a production-shaped stack for a few hours, then is destroyed.

| On the PC (prod) | In the AWS lab | Note |
|---|---|---|
| Compose service, blue/green | ECS Fargate service (one task) | image by digest from GHCR; amd64 tasks because our images are amd64-only |
| Traefik routing by Host | Application Load Balancer, HTTPS listener | ACM certificate for `lab-<app>.avkaiexplorer.com` |
| Cloudflare Tunnel | Public ALB (DNS-only CNAME in Cloudflare) | TLS ends at the ALB; no proxy in front |
| pg-prod | RDS PostgreSQL db.t4g.micro, single AZ, encrypted, private | skipped final snapshot, no deletion protection (lab only) |
| `secrets/*.env` | Secrets Manager (DB password) | the task pulls it at start; login and mail values are lab placeholders |
| `avk deploy` trust checks | `avk aws up` runs the same four checks first | an unapproved digest is refused before Terraform runs |
| Migration container | One-off ECS task, same image, command override | runs between the database apply and the service apply |
| Task Scheduler (agent, backups) | EventBridge (not built; the lab is manual) | |
| Docker logs, Loki | CloudWatch Logs, 1-day retention | |

Guard rails: no NAT gateway (about $33/month idle), no Multi-AZ, every resource tagged `project=avk-lab`, `up` refuses while a previous
session is not destroyed, and `down` fails if anything tagged `project=avk-lab` remains (the kept bootstrap bucket and roles are excluded).
GitHub gets no AWS key: the bootstrap stack creates an OIDC provider and a role per app that only
`repo:<owner>/<app>:environment:lab` may assume.

## Limits

The PC is a single point of failure: prod is down when it is off, asleep or offline. The alerting and status page
live outside the PC so you hear about it. This is a learning and demo platform, not a paid-service host.
