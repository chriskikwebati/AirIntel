# Running AirIntel on AWS

AirIntel can run entirely on AWS, defined as code with the AWS CDK in [`infra/`](../infra). It's serverless: nothing runs (or costs money) between requests.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        mobile["Mobile app<br/>(Expo)"]
        browser["Browser"]
    end

    subgraph AWS
        cf["CloudFront"]
        s3[("S3<br/>web app files")]
        apigw["API Gateway<br/>HTTP API"]
        api["Lambda<br/>FastAPI (Mangum)"]
        sched["EventBridge Scheduler<br/>every 30 min"]
        alert["Lambda<br/>alert check"]
        ddb[("DynamoDB<br/>devices, alert history")]
        sm["Secrets Manager"]
        cw["CloudWatch<br/>logs, metrics, alarms"]
        sns["SNS"]
    end

    browser --> cf --> s3
    browser -- "API calls" --> apigw
    mobile --> apigw --> api
    api <--> ddb
    sched --> alert
    alert <--> ddb
    alert -- "push" --> expo["Expo Push"]
    api & alert -- "AQI" --> aq["Open-Meteo / WAQI"]
    api & alert -. "secrets at cold start" .-> sm
    api & alert -. "logs, metrics" .-> cw
    cw -- "alarm" --> sns -- "email" --> you["You"]
```

| Piece | Service | Notes |
|---|---|---|
| API | API Gateway (HTTP API) + Lambda | The same FastAPI app as on Render, run through [Mangum](https://mangum.fastapiexpert.com/). Throttled to 20 requests/s overall on top of the app's per-IP limits. |
| Alert check | EventBridge Scheduler + Lambda | Calls the alert check directly every 30 minutes; no public endpoint or shared secret needed to trigger it. |
| Database | DynamoDB (on-demand) | `devices` keyed by push token; alert history keyed by device and time, deleted after 90 days by DynamoDB's TTL. See `backend/app/dynamo_store.py`. |
| Web app | S3 + CloudFront | Private bucket, served only through CloudFront (Origin Access Control), HTTPS only, security headers. |
| Secrets | Secrets Manager | `ALERT_CRON_SECRET` (generated) and `WAQI_TOKEN` (optional), read once per cold start. |
| Monitoring | CloudWatch + SNS | JSON logs kept 30 days. Alert-run results are published as metrics with the Embedded Metric Format. Alarms email you. |
| Cost control | AWS Budgets | Emails at 80% of the monthly budget ($5 by default) and when the forecast goes over. |
| Deploys | GitHub Actions + OIDC | Every push to `main` deploys. GitHub gets short-lived credentials from an IAM role; no AWS keys are stored anywhere. |

The local, Docker and Render setups are unchanged and still use Postgres. The backend picks DynamoDB when `DEVICES_TABLE` is set (`backend/app/store.py`).

### Alarms

| Alarm | Fires when |
|---|---|
| `AlertCheckNotRunning` | The alert check hasn't run in an hour. This catches the kind of silent outage the expired Render database caused. |
| `AlertCheckErrors` | The alert check Lambda crashed. |
| `PushFailuresAlarm` / `AqiFailuresAlarm` | Expo pushes or AQI lookups failed in the alert check two hours in a row. |
| `ApiServerErrors` | The API returned 5 or more 5xx responses in 15 minutes. |

### Cost

At this app's traffic, expect about **$0.50 a month**, almost all of it the Secrets Manager secret ($0.40). Lambda, API Gateway, DynamoDB, CloudFront, S3, EventBridge Scheduler and the alarms all stay within AWS's always-free allowances at this scale, and the first two budgets are free. Check AWS's current free tier for new accounts, which may also give you credits.

## First-time setup

You do this once, from your Mac. After that, GitHub Actions deploys every push to `main`.

**1. AWS account.** Create one at [aws.amazon.com](https://aws.amazon.com/), turn on MFA for the root user, and then stop using the root user. In **IAM Identity Center**, create a user for yourself with the `AdministratorAccess` permission set.

**2. Tools.**

```
brew install awscli
aws configure sso --profile airintel      # region: us-east-1
aws sso login --profile airintel
export AWS_PROFILE=airintel
```

Node and Python 3.12 are already installed for the rest of the project.

**3. Python environment for the CDK.**

```
cd infra
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**4. Bootstrap the CDK** (creates the bucket and roles the CDK deploys with):

```
bash build_lambda.sh
npx aws-cdk@2.1149.0 bootstrap
```

**5. Deploy.** From the repository root, with the virtual environment still active:

```
ALERT_EMAIL=you@example.com bash infra/deploy.sh
```

Review and accept the IAM changes when the CDK asks. At the end it prints the API and web app URLs and runs a smoke test. Then **confirm the email from AWS Notifications**, or alarms won't reach you.

**6. Let GitHub deploy.** In the repository's **Settings → Secrets and variables → Actions**:

| Kind | Name | Value |
|---|---|---|
| Variable | `AWS_DEPLOY_ROLE_ARN` | `GitHubDeployRoleArn` from the deploy output (also in `infra/cdk-outputs.json`) |
| Variable | `AWS_REGION` | `us-east-1` |
| Secret | `ALERT_EMAIL` | Your email. A secret, so it never shows in the public workflow logs. |

The **Deploy to AWS** workflow is skipped until `AWS_DEPLOY_ROLE_ARN` is set. The role only trusts this repository's `main` branch.

**Optional: WAQI backup source.** Secrets Manager → the `AppSecret...` secret → **Retrieve secret value → Edit** → set `WAQI_TOKEN`. New Lambda instances pick it up; to apply it at once, redeploy.

## Switching over from Render and Neon

Do these in order, so no one gets duplicate or missed alerts:

1. **Stop the old alert job.** GitHub → **Actions → AQI alert check → ⋯ → Disable workflow**. EventBridge now runs the check, and running both would send some alerts twice.
2. **Copy registered devices** from Neon to DynamoDB. The table name is in the DynamoDB console (it starts with `AirIntel-Devices`):

   ```
   cd backend
   DATABASE_URL=<Neon URL> DEVICES_TABLE=<table name> python scripts/copy_devices_to_dynamodb.py
   ```

3. **Point the apps at AWS.** Set `EXPO_PUBLIC_API_BASE_URL` in `mobile/.env` to the `ApiUrl` output and publish a new build. The web app is already pointed at AWS by `deploy.sh`.
4. **Keep the daily health check**, now checking AWS from outside: set the `BACKEND_URL` repository secret to the `ApiUrl` output.
5. After a week with no problems, **suspend the Render service and the Neon project**, and update the URLs in the README.

## Operating it

**Logs:** CloudWatch → **Log groups** → `AirIntel-ApiLogs…` and `AirIntel-AlertCheckLogs…`. The lines are the same JSON as on Render, so you can search by `request_id`. **Logs Insights** can query them:

```
fields time, status, path, duration_ms, request_id
| filter level = "ERROR" or status >= 500
| sort time desc
```

**Admin tool:** it works against AWS too.

```
cd backend
export BACKEND_URL=<ApiUrl>
export ALERT_CRON_SECRET=$(aws secretsmanager get-secret-value --secret-id <AppSecretArn> \
    --query SecretString --output text | python3 -c "import json,sys; print(json.load(sys.stdin)['ALERT_CRON_SECRET'])")
python scripts/airintel_admin.py stats --days 7
```

**Run the alert check now:**

```
aws lambda invoke --function-name <AlertCheckFunction name> /dev/stdout
```

**Metrics:** CloudWatch → **Metrics → AirIntel → Service** shows devices checked, alerts sent and failures per run.

**Tear it all down:** `cd infra && npx aws-cdk@2.1149.0 destroy`. The two DynamoDB tables are kept on purpose so you can't lose data by accident; delete them in the console if you mean to.
