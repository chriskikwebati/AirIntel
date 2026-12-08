"""The AWS deployment: the DynamoDB store and the Lambda handlers, against moto's mock AWS."""

import json
import os
from datetime import timedelta

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app import aws_lambda, dynamo_store, main, push
from app.aqi_client import AirQualityError
from app.dynamo_store import DynamoStore
from app.models import utcnow

from .conftest import VALID_TOKEN

SECRET = {"X-Alert-Secret": "right"}


@pytest.fixture
def aws(monkeypatch):
    """Mock AWS with the two tables laid out exactly as infra/airintel_stack.py creates them."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("DEVICES_TABLE", "devices")
    monkeypatch.setenv("ALERT_HISTORY_TABLE", "history")
    monkeypatch.setenv("ALERT_CRON_SECRET", "right")
    dynamo_store._dynamodb.cache_clear()
    with mock_aws():
        dynamodb = boto3.client("dynamodb")
        dynamodb.create_table(
            TableName="devices",
            KeySchema=[{"AttributeName": "push_token", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "push_token", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName="history",
            KeySchema=[
                {"AttributeName": "device_id", "KeyType": "HASH"},
                {"AttributeName": "checked_at", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "device_id", "AttributeType": "S"},
                {"AttributeName": "checked_at", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield DynamoStore.from_env()
    dynamo_store._dynamodb.cache_clear()


def fake_aqi(by_lat):
    def fetch(lat, lon):
        if by_lat[lat] is None:
            raise AirQualityError("down")
        return [{"aqi": by_lat[lat], "pollutant": "PM2.5"}]

    return fetch


def history(store):
    return store.history.scan()["Items"]


def test_api_uses_dynamodb_when_configured(aws):
    client = TestClient(main.app)
    payload = {"push_token": VALID_TOKEN, "lat": 38.9, "lon": -77.0}
    assert client.post("/api/alerts/register", json=payload).status_code == 200
    first_id = aws.list_devices()[0].id
    # Registering again moves the device but keeps its id.
    assert client.post("/api/alerts/register", json={**payload, "lat": 39.0}).status_code == 200
    devices = aws.list_devices()
    assert len(devices) == 1 and devices[0].lat == 39.0 and devices[0].id == first_id

    assert client.post("/api/alerts/unregister", json={"push_token": VALID_TOKEN}).status_code == 200
    assert aws.list_devices() == []


def test_alert_check_on_dynamodb(aws, monkeypatch):
    for token, lat in [("ExponentPushToken[risky]", 1.0), ("ExponentPushToken[clean]", 2.0), ("ExponentPushToken[down]", 3.0)]:
        aws.register_device(token, lat, 1.0)
    monkeypatch.setattr(push, "fetch_observations", fake_aqi({1.0: 180, 2.0: 20, 3.0: None}))
    sent = []
    monkeypatch.setattr(push, "send_expo_push", lambda token, title, body: sent.append(token))

    summary = push.run_alert_check(aws)

    assert summary == {"devices": 3, "checked": 2, "notified": 1, "aqi_failures": 1, "push_failures": 0, "removed": 0}
    assert sent == ["ExponentPushToken[risky]"]
    items = sorted(history(aws), key=lambda i: i["aqi"])
    assert [(int(i["aqi"]), i["notified"]) for i in items] == [(20, False), (180, True)]
    # Every history item expires through DynamoDB's TTL, about 90 days out.
    days_left = (items[0]["expires_at"] - int(utcnow().timestamp())) / 86400
    assert 89.9 < days_left <= 90

    # The device remembers it was alerted, so the next run doesn't alert again...
    assert push.run_alert_check(aws)["notified"] == 0
    # ...until the air clears and turns bad again.
    monkeypatch.setattr(push, "fetch_observations", fake_aqi({1.0: 20, 2.0: 20, 3.0: 20}))
    push.run_alert_check(aws)
    assert all(d.last_notified_risk_level is None for d in aws.list_devices())


def test_unregistered_device_is_removed_and_not_recreated(aws, monkeypatch):
    aws.register_device("ExponentPushToken[gone]", 1.0, 1.0)
    monkeypatch.setattr(push, "fetch_observations", fake_aqi({1.0: 180}))

    def not_registered(*_):
        raise push.DeviceNotRegistered("gone")

    monkeypatch.setattr(push, "send_expo_push", not_registered)
    assert push.run_alert_check(aws)["removed"] == 1
    assert aws.list_devices() == []

    # A device that unregisters while a check is running isn't brought back by the check.
    aws.register_device("ExponentPushToken[late]", 1.0, 1.0)
    device = aws.list_devices()[0]
    aws.unregister_device(device.push_token)
    aws.set_last_notified(device, "high")
    assert aws.list_devices() == []


def test_stats_on_dynamodb_match_the_sql_shape(aws):
    for token in ["ExponentPushToken[a]", "ExponentPushToken[b]", "ExponentPushToken[quiet]"]:
        aws.register_device(token, 1.0, 1.0)
    ids = {d.push_token: d.id for d in aws.list_devices()}
    a, b = ids["ExponentPushToken[a]"], ids["ExponentPushToken[b]"]
    now = utcnow()
    for device_id, checked_at, aqi, risk, pollutant, notified in [
        (a, now - timedelta(hours=1), 180, "high", "PM2.5", True),
        (a, now - timedelta(hours=2), 120, "moderate", "PM2.5", False),
        (b, now - timedelta(hours=3), 40, "low", "O3", False),
        (b, now - timedelta(days=20), 300, "very_high", "O3", True),  # outside the 7-day window
    ]:
        aws.history.put_item(
            Item={
                "device_id": device_id, "checked_at": checked_at.isoformat(), "aqi": aqi, "category_name": "x",
                "risk_level": risk, "dominant_pollutant": pollutant, "notified": notified,
            }
        )

    stats = TestClient(main.app).get("/internal/stats", params={"days": 7}, headers=SECRET).json()

    assert stats["registered_devices"] == 3
    assert stats["checks"] == 3
    assert stats["alerts_sent"] == 1
    assert stats["worst_aqi"] == 180
    assert {r["risk_level"]: r["checks"] for r in stats["by_risk_level"]} == {"high": 1, "moderate": 1, "low": 1}
    assert stats["by_pollutant"][0] == {"pollutant": "PM2.5", "checks": 2, "worst_aqi": 180}
    devices = {d["device_id"]: d for d in stats["devices"]}
    assert devices[a]["alerts_sent"] == 1 and devices[a]["checks"] == 2
    assert devices[b]["worst_aqi"] == 40
    assert stats["devices"][0]["device_id"] == a
    assert stats["devices"][-1]["checks"] == 0 and stats["devices"][-1]["last_checked_at"] is None
    assert all("push_token" not in d for d in stats["devices"])
    json.dumps(stats)  # no Decimals left over


def http_api_event(path, query="", source_ip="203.0.113.7"):
    """A minimal API Gateway HTTP API (payload v2) event, as Lambda receives it."""
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": query,
        "headers": {"host": "abc.execute-api.us-east-1.amazonaws.com"},
        "requestContext": {
            "http": {"method": "GET", "path": path, "protocol": "HTTP/1.1", "sourceIp": source_ip},
            "stage": "$default",
        },
        "isBase64Encoded": False,
    }


def test_lambda_api_handler_serves_the_app():
    response = aws_lambda.api_handler(http_api_event("/healthz"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"status": "ok"}
    assert "x-request-id" in {k.lower() for k in response["headers"]}


def test_lambda_rate_limit_is_per_caller_ip(monkeypatch):
    monkeypatch.setattr(main, "fetch_observations", lambda lat, lon: [{"aqi": 20, "pollutant": "O3"}])
    event = http_api_event("/api/aqi-risk", "lat=1&lon=1")
    statuses = [aws_lambda.api_handler(event, None)["statusCode"] for _ in range(31)]
    assert statuses[:30] == [200] * 30 and statuses[30] == 429
    # Another caller isn't affected.
    other = http_api_event("/api/aqi-risk", "lat=1&lon=1", source_ip="198.51.100.9")
    assert aws_lambda.api_handler(other, None)["statusCode"] == 200


def test_lambda_alert_check_publishes_metrics(aws, monkeypatch, capsys):
    aws.register_device(VALID_TOKEN, 1.0, 1.0)
    monkeypatch.setattr(push, "fetch_observations", fake_aqi({1.0: None}))

    summary = aws_lambda.alert_check_handler({}, None)

    assert summary["aqi_failures"] == 1
    emf = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line]
    assert len(emf) == 1
    metrics = emf[0]["_aws"]["CloudWatchMetrics"][0]
    assert metrics["Namespace"] == "AirIntel"
    assert emf[0]["AqiFailures"] == 1 and emf[0]["Service"] == "AlertCheck"


def test_secrets_are_loaded_from_secrets_manager(aws, monkeypatch):
    monkeypatch.delenv("ALERT_CRON_SECRET")
    monkeypatch.delenv("WAQI_TOKEN", raising=False)
    arn = boto3.client("secretsmanager").create_secret(
        Name="airintel", SecretString=json.dumps({"ALERT_CRON_SECRET": "from-aws", "WAQI_TOKEN": ""})
    )["ARN"]
    monkeypatch.setenv("APP_SECRET_ARN", arn)

    aws_lambda.load_secrets()

    assert os.environ["ALERT_CRON_SECRET"] == "from-aws"
    assert "WAQI_TOKEN" not in os.environ  # empty values are skipped
