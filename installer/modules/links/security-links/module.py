"""links/security-links - rules that need both the network and the cluster."""


def parameters(ctx):
    # cloudformation deploy preserves the previous VPCESecurityGroupId on updates.
    # New stacks use its empty default and leave endpoint ingress to compute.
    return {
        "ALBSecurityGroupId": ctx.outputs["network"]["ALBSecurityGroupId"],
        "ClusterSecurityGroupId": ctx.outputs["compute"]["ClusterSecurityGroupId"],
    }
