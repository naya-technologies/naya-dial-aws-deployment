"""network/adopted - the VPCStack of the earlier installer (see dial_install.adopt). Creates nothing."""

from dial_install import adopt


def finalize_outputs(ctx, raw):
    out = adopt.slot_outputs(ctx, "network")
    kind = "Public" if ctx.cfg["network"]["exposure"] == "public" else "Private"
    out["AlbSubnetIds"] = f"{out[f'{kind}Subnet1Id']},{out[f'{kind}Subnet2Id']}"
    return out
