"""Everything AirIntel needs on AWS, as one CloudFormation stack.

    Mobile / web app ──> API Gateway (HTTP API) ──> Lambda (FastAPI) ──> DynamoDB
    EventBridge Scheduler (every 30 min) ──> Lambda (alert check) ──> DynamoDB, Expo push
    Web app files: S3 (private) ──> CloudFront
    Secrets Manager: ALERT_CRON_SECRET, WAQI_TOKEN
    CloudWatch alarms ──> SNS ──> email;  AWS Budgets ──> email

Everything is serverless and billed per use, so an idle month costs close to nothing. The one
fixed cost is the Secrets Manager secret (about $0.40 a month).
"""

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk.aws_apigatewayv2_integrations import HttpLambdaIntegration
from constructs import Construct

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"


class AirIntelStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        lambda_code_path: str,
        alert_email: str | None = None,
        monthly_budget_usd: float = 5,
        github_repo: str | None = None,
        github_oidc_provider_arn: str | None = None,
        **kwargs,
    ):
        super().__init__(scope, construct_id, **kwargs)

        # ---- Data -----------------------------------------------------------------------
        devices = dynamodb.TableV2(
            self,
            "Devices",
            partition_key=dynamodb.Attribute(name="push_token", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            removal_policy=RemovalPolicy.RETAIN,
        )
        history = dynamodb.TableV2(
            self,
            "AlertHistory",
            partition_key=dynamodb.Attribute(name="device_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="checked_at", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute="expires_at",  # DynamoDB deletes readings after 90 days
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ALERT_CRON_SECRET is generated; set WAQI_TOKEN in the console if you want the backup source.
        app_secret = secretsmanager.Secret(
            self,
            "AppSecret",
            description="AirIntel: ALERT_CRON_SECRET (generated) and WAQI_TOKEN (optional)",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                secret_string_template='{"WAQI_TOKEN": ""}',
                generate_string_key="ALERT_CRON_SECRET",
                exclude_punctuation=True,
                password_length=40,
            ),
        )

        # ---- Web app: private S3 bucket behind CloudFront -------------------------------
        site_bucket = s3.Bucket(
            self,
            "WebAppBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,  # it only holds build output, which deploy.sh can recreate
        )
        distribution = cloudfront.Distribution(
            self,
            "WebApp",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
            ),
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,  # North America and Europe edges only
        )

        # ---- Compute --------------------------------------------------------------------
        code = lambda_.Code.from_asset(lambda_code_path)
        common = dict(
            code=code,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,  # Graviton: about 20% cheaper than x86
            memory_size=512,
        )
        env = {
            "DEVICES_TABLE": devices.table_name,
            "ALERT_HISTORY_TABLE": history.table_name,
            "APP_SECRET_ARN": app_secret.secret_arn,
            "LOG_LEVEL": "INFO",
        }

        api_fn = lambda_.Function(
            self,
            "ApiFunction",
            handler="app.aws_lambda.api_handler",
            timeout=Duration.seconds(30),
            environment={**env, "ALLOWED_ORIGINS": f"https://{distribution.distribution_domain_name}"},
            log_group=self._log_group("ApiLogs"),
            **common,
        )
        alert_fn = lambda_.Function(
            self,
            "AlertCheckFunction",
            handler="app.aws_lambda.alert_check_handler",
            timeout=Duration.minutes(5),
            environment=env,
            log_group=self._log_group("AlertCheckLogs"),
            **common,
        )

        # Least privilege: each function gets only the table access it uses.
        devices.grant_read_write_data(api_fn)
        history.grant_read_data(api_fn)  # /internal/stats
        devices.grant_read_write_data(alert_fn)
        history.grant_write_data(alert_fn)
        app_secret.grant_read(api_fn)
        app_secret.grant_read(alert_fn)

        http_api = apigw.HttpApi(
            self,
            "HttpApi",
            description="AirIntel API",
            default_integration=HttpLambdaIntegration("ApiIntegration", api_fn),
        )
        # An account-wide cap on top of the app's per-IP limits, so a flood of requests can't
        # run up the bill. The app itself handles CORS.
        stage = http_api.default_stage.node.default_child
        stage.default_route_settings = apigw.CfnStage.RouteSettingsProperty(
            throttling_rate_limit=20, throttling_burst_limit=40
        )

        scheduler.Schedule(
            self,
            "AlertCheckSchedule",
            description="Run the AirIntel push alert check",
            schedule=scheduler.ScheduleExpression.rate(Duration.minutes(30)),
            target=targets.LambdaInvoke(
                alert_fn,
                retry_attempts=1,
                max_event_age=Duration.minutes(15),
            ),
        )

        # ---- Monitoring -----------------------------------------------------------------
        alarm_topic = sns.Topic(self, "AlarmTopic", display_name="AirIntel alarms")
        if alert_email:
            alarm_topic.add_subscription(subscriptions.EmailSubscription(alert_email))
        notify = cw_actions.SnsAction(alarm_topic)

        def alarm(name, description, metric, threshold, periods=1, comparison=None, missing=None):
            a = cloudwatch.Alarm(
                self,
                name,
                alarm_description=description,
                metric=metric,
                threshold=threshold,
                evaluation_periods=periods,
                comparison_operator=comparison
                or cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=missing or cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            a.add_alarm_action(notify)
            a.add_ok_action(notify)
            return a

        hour = Duration.hours(1)
        alarm(
            "AlertCheckErrors",
            "The alert check Lambda crashed.",
            alert_fn.metric_errors(period=hour),
            1,
        )
        # The lesson from the Neon outage: a job that silently stops is the worst failure.
        # No invocations in an hour (two missed runs) is an alarm, and so is no data at all.
        alarm(
            "AlertCheckNotRunning",
            "The alert check hasn't run in the last hour.",
            alert_fn.metric_invocations(period=hour),
            1,
            comparison=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            missing=cloudwatch.TreatMissingData.BREACHING,
        )
        for metric_name, what in [("PushFailures", "Expo push"), ("AqiFailures", "air quality lookups")]:
            alarm(
                f"{metric_name}Alarm",
                f"{what} failed in the alert check two hours in a row.",
                cloudwatch.Metric(
                    namespace="AirIntel",
                    metric_name=metric_name,
                    dimensions_map={"Service": "AlertCheck"},
                    statistic="Sum",
                    period=hour,
                ),
                1,
                periods=2,
            )
        alarm(
            "ApiServerErrors",
            "The API returned 5 or more server errors in 15 minutes.",
            http_api.metric_server_error(period=Duration.minutes(15), statistic="Sum"),
            5,
        )

        if alert_email:
            budgets.CfnBudget(
                self,
                "MonthlyBudget",
                budget=budgets.CfnBudget.BudgetDataProperty(
                    budget_type="COST",
                    time_unit="MONTHLY",
                    budget_limit=budgets.CfnBudget.SpendProperty(amount=monthly_budget_usd, unit="USD"),
                    budget_name="airintel-monthly",
                ),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            comparison_operator="GREATER_THAN",
                            notification_type=notification_type,
                            threshold=threshold,
                            threshold_type="PERCENTAGE",
                        ),
                        subscribers=[budgets.CfnBudget.SubscriberProperty(address=alert_email, subscription_type="EMAIL")],
                    )
                    for notification_type, threshold in [("ACTUAL", 80), ("FORECASTED", 100)]
                ],
            )

        # ---- Deploys from GitHub Actions, with no stored AWS keys ------------------------
        if github_repo:
            self._github_deploy_role(github_repo, github_oidc_provider_arn, site_bucket, distribution)

        CfnOutput(self, "ApiUrl", value=http_api.api_endpoint)
        CfnOutput(self, "WebAppUrl", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "WebAppBucketName", value=site_bucket.bucket_name)
        CfnOutput(self, "DistributionId", value=distribution.distribution_id)
        CfnOutput(self, "AppSecretArn", value=app_secret.secret_arn)
        CfnOutput(self, "AlarmTopicArn", value=alarm_topic.topic_arn)

    def _log_group(self, construct_id):
        return logs.LogGroup(
            self,
            construct_id,
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

    def _github_deploy_role(self, repo, provider_arn, site_bucket, distribution):
        """An IAM role that GitHub Actions on the main branch of `repo` can assume through OIDC.

        It can only assume the CDK bootstrap roles (which do the actual deploy) and upload the
        web app. An AWS account holds one GitHub OIDC provider; pass its ARN if one exists.
        """
        if provider_arn:
            provider = iam.OidcProviderNative.from_oidc_provider_arn(self, "GitHubOidc", provider_arn)
        else:
            provider = iam.OidcProviderNative(
                self, "GitHubOidc", url=GITHUB_OIDC_URL, client_ids=["sts.amazonaws.com"]
            )
        role = iam.Role(
            self,
            "GitHubDeployRole",
            description=f"Deploys AirIntel from GitHub Actions ({repo}, main branch)",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.OpenIdConnectPrincipal(
                provider,
                conditions={
                    "StringEquals": {
                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                        "token.actions.githubusercontent.com:sub": f"repo:{repo}:ref:refs/heads/main",
                    }
                },
            ),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[f"arn:{self.partition}:iam::{self.account}:role/cdk-*"],
            )
        )
        site_bucket.grant_read_write(role)
        site_bucket.grant_delete(role)
        distribution.grant_create_invalidation(role)
        CfnOutput(self, "GitHubDeployRoleArn", value=role.role_arn)
