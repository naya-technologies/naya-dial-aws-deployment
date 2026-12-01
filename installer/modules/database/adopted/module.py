"""database/adopted - the DatabaseStack of the earlier installer (see dial_install.adopt). Creates nothing."""

from dial_install import adopt


def finalize_outputs(ctx, raw):
    return adopt.slot_outputs(ctx, "database")
