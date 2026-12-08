#!/usr/bin/env python3
"""CDK app for AirIntel on AWS. See docs/AWS.md for how to deploy it.

Settings come from cdk.json and can be overridden with -c key=value, e.g. -c alertEmail=you@example.com.
"""

import os
from pathlib import Path

import aws_cdk as cdk

from airintel_stack import AirIntelStack

app = cdk.App()
ctx = app.node.try_get_context

lambda_code = Path(__file__).parent / "build" / "lambda"
if not lambda_code.is_dir():
    raise SystemExit("Lambda bundle missing: run infra/build_lambda.sh first (deploy.sh does this for you).")

AirIntelStack(
    app,
    "AirIntel",
    lambda_code_path=str(lambda_code),
    alert_email=ctx("alertEmail") or os.getenv("ALERT_EMAIL") or None,
    monthly_budget_usd=float(ctx("monthlyBudgetUsd") or 5),
    github_repo=ctx("githubRepo") or None,
    github_oidc_provider_arn=ctx("githubOidcProviderArn") or None,
    env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region=os.getenv("CDK_DEFAULT_REGION")),
    description="AirIntel: asthma air-quality API, push alerts and web app",
)
cdk.Tags.of(app).add("project", "airintel")

app.synth()
