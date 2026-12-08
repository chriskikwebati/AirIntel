"""DynamoDB storage, used when AirIntel runs on AWS.

Two tables, both created by the CDK stack in infra/:

* devices (partition key push_token): one item per registered device, with a generated
  device_id, its location and the last risk level it was alerted about.
* alert history (partition key device_id, sort key checked_at): one item per device per
  alert check. Each item has an expires_at attribute, so DynamoDB's TTL deletes it after
  90 days and no pruning job is needed.

Statistics are computed in Python from a scan of the history in the requested window. That
reads the whole table, which is fine at this app's scale (a few thousand items per device).
"""

import os
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from functools import lru_cache

from .models import utcnow

HISTORY_RETENTION = timedelta(days=90)


def is_configured():
    return bool(os.getenv("DEVICES_TABLE"))


@lru_cache(maxsize=1)
def _dynamodb():
    # Imported here so the SQL deployments don't need boto3. Cached so a warm Lambda reuses it.
    import boto3

    return boto3.resource("dynamodb")


@dataclass
class DeviceRecord:
    id: str
    push_token: str
    lat: float
    lon: float
    last_notified_risk_level: str | None


def _scan(table, **kwargs):
    while True:
        page = table.scan(**kwargs)
        yield from page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _number(value):
    """DynamoDB returns numbers as Decimal; turn them back into int or float for JSON."""
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


class DynamoStore:
    def __init__(self, devices_table, history_table):
        self.devices = devices_table
        self.history = history_table

    @classmethod
    def from_env(cls):
        dynamodb = _dynamodb()
        return cls(dynamodb.Table(os.environ["DEVICES_TABLE"]), dynamodb.Table(os.environ["ALERT_HISTORY_TABLE"]))

    def register_device(self, push_token, lat, lon):
        # One atomic upsert. A device keeps its device_id when it registers again.
        self.devices.update_item(
            Key={"push_token": push_token},
            UpdateExpression="SET lat = :lat, lon = :lon, updated_at = :now, device_id = if_not_exists(device_id, :id)",
            ExpressionAttributeValues={
                ":lat": Decimal(str(lat)),
                ":lon": Decimal(str(lon)),
                ":now": utcnow().isoformat(),
                ":id": uuid.uuid4().hex,
            },
        )

    def unregister_device(self, push_token):
        self.devices.delete_item(Key={"push_token": push_token})

    def list_devices(self):
        return [
            DeviceRecord(
                id=item["device_id"],
                push_token=item["push_token"],
                lat=float(item["lat"]),
                lon=float(item["lon"]),
                last_notified_risk_level=item.get("last_notified_risk_level"),
            )
            for item in _scan(self.devices)
        ]

    def set_last_notified(self, device, risk_level):
        if risk_level == device.last_notified_risk_level:
            return
        if risk_level is None:
            update, values = "REMOVE last_notified_risk_level", {}
        else:
            update, values = "SET last_notified_risk_level = :level", {":level": risk_level}
        try:
            # The condition stops this from re-creating a device that unregistered mid-check.
            self.devices.update_item(
                Key={"push_token": device.push_token},
                UpdateExpression=update,
                ConditionExpression="attribute_exists(push_token)",
                **({"ExpressionAttributeValues": values} if values else {}),
            )
        except self.devices.meta.client.exceptions.ConditionalCheckFailedException:
            return
        device.last_notified_risk_level = risk_level

    def remove_device(self, device):
        self.devices.delete_item(Key={"push_token": device.push_token})

    def add_history(self, device, risk, notified):
        now = utcnow()
        self.history.put_item(
            Item={
                "device_id": device.id,
                "checked_at": now.isoformat(),
                "aqi": round(risk["aqi"]),
                "category_name": risk["category_name"],
                "risk_level": risk["risk_level"],
                "dominant_pollutant": risk["dominant_pollutant"],
                "notified": notified,
                "expires_at": int((now + HISTORY_RETENTION).timestamp()),
            }
        )

    def prune_history(self, before):
        # DynamoDB's TTL deletes expired items on its own.
        pass

    def commit(self):
        # Every write above is already saved.
        pass

    def stats(self, days):
        """The same shape as the SQL version in app/stats.py."""
        since = utcnow() - timedelta(days=days)
        rows = list(
            _scan(
                self.history,
                FilterExpression="checked_at >= :since",
                ExpressionAttributeValues={":since": since.isoformat()},
            )
        )
        device_ids = [item["device_id"] for item in _scan(self.devices, ProjectionExpression="device_id")]

        by_level, by_pollutant = defaultdict(list), defaultdict(list)
        per_device = {device_id: [] for device_id in device_ids}
        for row in rows:
            by_level[row["risk_level"]].append(row)
            by_pollutant[row["dominant_pollutant"]].append(row)
            if row["device_id"] in per_device:
                per_device[row["device_id"]].append(row)

        def worst(group):
            return _number(max(r["aqi"] for r in group)) if group else None

        def sent(group):
            return sum(1 for r in group if r["notified"])

        devices = [
            {
                "device_id": device_id,
                "checks": len(group),
                "alerts_sent": sent(group),
                "worst_aqi": worst(group),
                "last_checked_at": max(r["checked_at"] for r in group) if group else None,
            }
            for device_id, group in per_device.items()
        ]
        devices.sort(key=lambda d: (-d["alerts_sent"], -(d["worst_aqi"] if d["worst_aqi"] is not None else -1), d["device_id"]))

        return {
            "days": days,
            "since": since.isoformat(),
            "registered_devices": len(device_ids),
            "checks": len(rows),
            "alerts_sent": sent(rows),
            "worst_aqi": worst(rows),
            "by_risk_level": sorted(
                (
                    {
                        "risk_level": level,
                        "checks": len(group),
                        "avg_aqi": round(sum(float(r["aqi"]) for r in group) / len(group), 1),
                    }
                    for level, group in by_level.items()
                ),
                key=lambda r: (-r["checks"], r["risk_level"]),
            ),
            "by_pollutant": sorted(
                (
                    {"pollutant": pollutant, "checks": len(group), "worst_aqi": worst(group)}
                    for pollutant, group in by_pollutant.items()
                ),
                key=lambda r: (-r["checks"], r["pollutant"]),
            ),
            "devices": devices,
        }
