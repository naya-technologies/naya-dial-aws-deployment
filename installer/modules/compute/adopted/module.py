"""compute/adopted - the EKSStack of the earlier installer (see dial_install.adopt). Creates nothing.

Its node groups were made with fixed sizes and without the Cluster Autoscaler's tags, so no autoscaler is installed
(an empty ClusterAutoscalerRoleArn tells bootstrap to skip it)."""

from dial_install import adopt


def finalize_outputs(ctx, raw):
    return {**adopt.slot_outputs(ctx, "compute"), "ClusterAutoscalerRoleArn": ""}
