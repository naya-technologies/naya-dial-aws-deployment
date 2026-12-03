"""The evaluation components of the platform chart (`ef-backend`, `eval-metrics`, from chart 2026.11).

The chart does not create their credentials. The installer does, before Helm starts the pods:
- a PostgreSQL role `dial_ef` with two databases (`dial_ef_meta`, `dial_ef_analytics`), made by the database Job (db_bootstrap);
- the namespace Secrets `<release>-ef-backend-env` and `<release>-eval-metrics-env`;
- the service key both use towards DIAL Core, registered in Core's configuration (values/placeholders.py).
Passwords and the key are derived (HMAC) from secrets the installation already has, so no new key is needed in the
Secrets Manager secret and an installation that predates this keeps working.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Callable

import yaml

from .context import Context

DATABASE_USER = "dial_ef"
DATABASES = ("dial_ef_meta", "dial_ef_analytics")


def enabled(values: dict) -> bool:
    return bool((values.get("ef-backend") or {}).get("enabled"))


def _derive(secret: str, purpose: str, size: int) -> str:
    digest = hmac.new(secret.encode(), f"dial-install/{purpose}".encode(), hashlib.sha256).digest()
    return base64.b32encode(digest).decode().rstrip("=").lower()[:size]        # letters and digits only: safe in URLs and SQL


def database_password(ctx: Context) -> str:
    return _derive(ctx.secret["db_master_password"], "evaluation-database-password", 32)


def service_key(ctx: Context) -> str:
    return _derive(ctx.secret["dial_api_key"], "evaluation-service-key", 48)


def image(values: dict) -> str | None:
    """The image that makes the databases: the platform's own analytics image (Python with the PostgreSQL driver, part of
    every release in the Marketplace), so no extra image is needed."""
    found = (values.get("superset") or {}).get("image") or {}
    if not all(found.get(key) for key in ("registry", "repository", "tag")):
        return None
    return f"{found['registry']}/{found['repository']}:{found['tag']}"


# The connection comes from the libpq variables (PGHOST, PGPASSWORD, PGSSLMODE, ...). Safe to run again.
SCRIPT = """
import os
import psycopg2

connection = psycopg2.connect("")
connection.autocommit = True                      # CREATE DATABASE cannot run inside a transaction
cursor = connection.cursor()
cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'dial_ef'")
if not cursor.fetchone():
    cursor.execute("CREATE ROLE dial_ef LOGIN")
cursor.execute("ALTER ROLE dial_ef PASSWORD %s", (os.environ["EF_DATABASE_PASSWORD"],))
cursor.execute("GRANT dial_ef TO CURRENT_USER")   # the master user must be a member to create databases owned by it
for name in ("dial_ef_meta", "dial_ef_analytics"):
    cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
    if not cursor.fetchone():
        cursor.execute("CREATE DATABASE " + name + " OWNER dial_ef")
print("evaluation databases are ready")
"""


def secret_documents(ctx: Context) -> list[dict]:
    release = ctx.release["helm_release"]
    meta = {"namespace": release["namespace"], "labels": {"app.kubernetes.io/managed-by": "dial-install"}}
    return [
        {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
         "metadata": {"name": f"{release['name']}-ef-backend-env", **meta},
         "stringData": {"POSTGRES_META_DATASOURCE_PASSWORD": database_password(ctx),
                        "POSTGRES_ANALYTICS_DATASOURCE_PASSWORD": database_password(ctx),
                        "DIAL_EF_API_KEY": service_key(ctx)}},
        {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
         "metadata": {"name": f"{release['name']}-eval-metrics-env", **meta},
         "stringData": {"DIAL_API_KEY": service_key(ctx)}},
    ]


def create_secrets(ctx: Context, say: Callable[[str], None]) -> None:
    say("  Creating the credentials of the evaluation components")
    for document in secret_documents(ctx):
        ctx.cloud.kubectl("apply", "-f", "-", write=True, input_text=yaml.safe_dump(document))
