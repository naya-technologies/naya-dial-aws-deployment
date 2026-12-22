"""An external network must not leave an existing installer-owned endpoint stack behind."""

from dial_install import endpoints
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail


def check(ctx):
    try:
        endpoints.require_no_managed_stack(ctx)
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("endpoints", error.message, error.hint)]
    return []
