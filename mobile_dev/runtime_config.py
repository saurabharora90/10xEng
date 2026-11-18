"""Reject local-only fallbacks in Cloud Run before initializing shared state."""

import os

import psycopg
from psycopg.conninfo import conninfo_to_dict

from mobile_dev import pubsub_config


def validate_database(database_url):
    try:
        values = conninfo_to_dict(database_url or "")
        valid = bool(values.get("host") and values.get("dbname"))
    except (psycopg.Error, TypeError, ValueError):
        valid = False
    if not valid:
        raise RuntimeError("Configure an explicit PostgreSQL host and database") from None
    if os.environ.get("K_SERVICE") and os.environ.get("PUBSUB_EMULATOR_HOST"):
        raise RuntimeError("The Pub/Sub emulator is not permitted on Cloud Run")


def validate_api():
    if not os.environ.get("K_SERVICE"):
        return
    validate_database(os.environ.get("MOBILE_DEV_DATABASE_URL"))
    if os.environ.get("MOBILE_DEV_UI_AUTH") != "google":
        raise RuntimeError("Cloud Run requires Google browser sign-in")
    pubsub_config.Config.from_env()
