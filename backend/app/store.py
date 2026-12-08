"""Where devices and alert history are kept.

The API and the alert check talk to a "store" instead of to a database directly, so the same
code runs on either backend:

* SqlStore: Postgres (or SQLite) through SQLAlchemy. Used locally, in Docker and on Render.
* DynamoStore (app/dynamo_store.py): DynamoDB. Used on AWS, chosen when DEVICES_TABLE is set.

A store hands out device objects with these attributes: id, push_token, lat, lon and
last_notified_risk_level.
"""

from sqlalchemy.orm import Session

from . import dynamo_store
from .db import get_db
from .models import AlertHistory, Device
from .stats import alert_stats


class SqlStore:
    def __init__(self, db: Session):
        self.db = db

    def register_device(self, push_token, lat, lon):
        device = self.db.query(Device).filter(Device.push_token == push_token).first()
        if device:
            device.lat = lat
            device.lon = lon
        else:
            self.db.add(Device(push_token=push_token, lat=lat, lon=lon))
        self.db.commit()

    def unregister_device(self, push_token):
        self.db.query(Device).filter(Device.push_token == push_token).delete()
        self.db.commit()

    def list_devices(self):
        return self.db.query(Device).all()

    def set_last_notified(self, device, risk_level):
        device.last_notified_risk_level = risk_level

    def remove_device(self, device):
        self.db.delete(device)

    def add_history(self, device, risk, notified):
        self.db.add(
            AlertHistory(
                device_id=device.id,
                aqi=round(risk["aqi"]),
                category_name=risk["category_name"],
                risk_level=risk["risk_level"],
                dominant_pollutant=risk["dominant_pollutant"],
                notified=notified,
            )
        )

    def prune_history(self, before):
        self.db.query(AlertHistory).filter(AlertHistory.checked_at < before).delete(synchronize_session=False)

    def commit(self):
        self.db.commit()

    def stats(self, days):
        return alert_stats(self.db, days)


def get_store():
    """FastAPI dependency: DynamoDB when it's configured, otherwise the SQL database."""
    if dynamo_store.is_configured():
        yield dynamo_store.DynamoStore.from_env()
        return
    db_session = get_db()
    db = next(db_session)  # raises 503 if DATABASE_URL is unset
    try:
        yield SqlStore(db)
    finally:
        db_session.close()
