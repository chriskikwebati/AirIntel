"""AWS Lambda entry points. The CDK stack in infra/ wires these up.

* api_handler: the whole FastAPI app behind API Gateway (HTTP API), through Mangum.
* alert_check_handler: run by EventBridge Scheduler every 30 minutes. It calls the alert check
  directly, so on AWS there's no public endpoint or shared secret involved in triggering it.
"""

import json
import os
import sys
import time

from mangum import Mangum


def load_secrets():
    """Copy values from the Secrets Manager secret named by APP_SECRET_ARN into the environment.

    Runs once per cold start. Values already in the environment win, and empty ones are skipped
    (WAQI_TOKEN stays empty until you set it). A failure here fails the cold start loudly
    rather than running with missing secrets.
    """
    arn = os.getenv("APP_SECRET_ARN")
    if not arn:
        return
    import boto3

    secret = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"])
    for key, value in secret.items():
        if value and not os.getenv(key):
            os.environ[key] = str(value)


load_secrets()

from .dynamo_store import DynamoStore  # noqa: E402
from .main import app  # noqa: E402
from .push import run_alert_check  # noqa: E402

# There's no SQL database on AWS, so there are no migrations to run on startup.
api_handler = Mangum(app, lifespan="off")

METRIC_NAMES = {
    "devices": "Devices",
    "checked": "DevicesChecked",
    "notified": "AlertsSent",
    "aqi_failures": "AqiFailures",
    "push_failures": "PushFailures",
    "removed": "DevicesRemoved",
}


def emit_metrics(summary):
    """Publish the run's summary as CloudWatch metrics using the Embedded Metric Format.

    CloudWatch turns this one log line into metrics, so no extra API calls or permissions
    are needed. The stack alarms on PushFailures and AqiFailures.
    """
    entry = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": "AirIntel",
                    "Dimensions": [["Service"]],
                    "Metrics": [{"Name": name, "Unit": "Count"} for name in METRIC_NAMES.values()],
                }
            ],
        },
        "Service": "AlertCheck",
        **{name: summary.get(key, 0) for key, name in METRIC_NAMES.items()},
    }
    sys.stdout.write(json.dumps(entry) + "\n")
    sys.stdout.flush()


def alert_check_handler(event, context):
    summary = run_alert_check(DynamoStore.from_env())
    emit_metrics(summary)
    return summary
