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


def sql_script() -> str:
    """Role and databases for EF (it migrates the schemas itself). The master user must be a member of the role to own databases for it."""
    return r"""psql --set=ON_ERROR_STOP=1 --set=ef_password="${EF_DATABASE_PASSWORD}" <<'SQL'
SELECT 'CREATE ROLE dial_ef LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dial_ef')
\gexec
ALTER ROLE dial_ef PASSWORD :'ef_password';
GRANT dial_ef TO CURRENT_USER;
SELECT 'CREATE DATABASE dial_ef_meta OWNER dial_ef' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'dial_ef_meta')
\gexec
SELECT 'CREATE DATABASE dial_ef_analytics OWNER dial_ef' WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'dial_ef_analytics')
\gexec
SQL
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
