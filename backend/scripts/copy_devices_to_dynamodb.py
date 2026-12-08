#!/usr/bin/env python3
"""One-time copy of registered devices from the Postgres database into DynamoDB.

Run it once when switching from Render/Neon to AWS, so people who turned on alerts keep
getting them. Alert history isn't copied; the stats start fresh on AWS. Safe to run twice.

    cd backend
    DATABASE_URL=postgresql://...  DEVICES_TABLE=<from the AWS console>  \\
        python scripts/copy_devices_to_dynamodb.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import SessionLocal  # noqa: E402
from app.dynamo_store import DynamoStore, _dynamodb  # noqa: E402
from app.models import Device  # noqa: E402


def main():
    if SessionLocal is None or not os.getenv("DEVICES_TABLE"):
        sys.exit("Set DATABASE_URL (the source) and DEVICES_TABLE (the destination).")
    store = DynamoStore(_dynamodb().Table(os.environ["DEVICES_TABLE"]), history_table=None)
    db = SessionLocal()
    try:
        devices = db.query(Device).all()
        for device in devices:
            store.register_device(device.push_token, device.lat, device.lon)
            if device.last_notified_risk_level:
                record = next(d for d in store.list_devices() if d.push_token == device.push_token)
                store.set_last_notified(record, device.last_notified_risk_level)
    finally:
        db.close()
    print(f"Copied {len(devices)} devices to {os.environ['DEVICES_TABLE']}.")


if __name__ == "__main__":
    main()
