"""Checks on the synthesized CloudFormation template, so infra changes are caught in CI."""

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from airintel_stack import AirIntelStack


def synth(tmp_path, **kwargs):
    (tmp_path / "app").mkdir()
    app = cdk.App()
    stack = AirIntelStack(app, "Test", lambda_code_path=str(tmp_path), **kwargs)
    return Template.from_stack(stack)


@pytest.fixture
def template(tmp_path):
    return synth(tmp_path, alert_email="ops@example.com", github_repo="owner/repo")


def test_tables_are_on_demand_and_history_expires(template):
    template.resource_count_is("AWS::DynamoDB::GlobalTable", 2)
    template.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {"TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True}, "BillingMode": "PAY_PER_REQUEST"},
    )


def test_two_arm_functions_with_the_right_handlers(template):
    for handler in ["app.aws_lambda.api_handler", "app.aws_lambda.alert_check_handler"]:
        template.has_resource_properties(
            "AWS::Lambda::Function",
            {"Handler": handler, "Runtime": "python3.12", "Architectures": ["arm64"]},
        )


def test_alert_check_runs_every_30_minutes(template):
    template.has_resource_properties("AWS::Scheduler::Schedule", {"ScheduleExpression": "rate(30 minutes)"})


def test_api_is_throttled(template):
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {"DefaultRouteSettings": {"ThrottlingRateLimit": 20, "ThrottlingBurstLimit": 40}},
    )


def test_web_bucket_is_private(template):
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {"PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "RestrictPublicBuckets": True}},
    )


def test_silent_alert_check_outage_raises_an_alarm(template):
    template.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {"MetricName": "Invocations", "ComparisonOperator": "LessThanThreshold", "TreatMissingData": "breaching"},
    )
    template.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "ops@example.com"})
    template.resource_count_is("AWS::Budgets::Budget", 1)


def test_github_role_is_limited_to_main_branch(template):
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {"Condition": {"StringEquals": Match.object_like({"token.actions.githubusercontent.com:sub": "repo:owner/repo:ref:refs/heads/main"})}}
                        )
                    ]
                )
            }
        },
    )


def test_optional_parts_are_left_out(tmp_path):
    template = synth(tmp_path)
    template.resource_count_is("AWS::Budgets::Budget", 0)
    template.resource_count_is("AWS::SNS::Subscription", 0)
    template.resource_count_is("AWS::IAM::OIDCProvider", 0)
