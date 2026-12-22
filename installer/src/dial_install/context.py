"""Everything a module hook may need, in one object."""

from __future__ import annotations

from dataclasses import dataclass, field

from .cloud import Cloud
from .errors import CommandError, InstallerError


@dataclass
class Context:
    cfg: dict                       # resolved config (see config.resolve)
    release: dict                   # installer.yaml + the selected release manifest
    cloud: Cloud
    outputs: dict[str, dict[str, str]] = field(default_factory=dict)   # slot -> stack outputs
    secret: dict[str, str] | None = None
    cache: dict = field(default_factory=dict)                          # per-run memo for read-only lookups
    modules: list = field(default_factory=list)                        # the selected modules, in execution order

    @property
    def name(self) -> str:
        return self.cfg["name"]

    @property
    def region(self) -> str:
        return self.cfg["aws"]["region"]

    @property
    def cluster_name(self) -> str:
        return self.cfg.get("adopt", {}).get("cluster_name") or f"{self.name}-cluster"

    def existing_cluster(self, *, refresh: bool = False) -> dict | None:
        """Read EKS once for preflight. Refresh after creating or deleting infrastructure."""
        if refresh or "existing_cluster" not in self.cache:
            try:
                data = self.cloud.aws_json("eks", "describe-cluster", "--name", self.cluster_name)
            except CommandError as error:
                if not (error.stderr.startswith("ResourceNotFoundException") or "(ResourceNotFoundException)" in error.stderr):
                    raise InstallerError(f"Cannot check EKS cluster {self.cluster_name} with eks:DescribeCluster.",
                                         error.stderr) from error
                cluster = None
            except ValueError as error:
                raise InstallerError(f"Invalid DescribeCluster response for {self.cluster_name}.") from error
            else:
                cluster = data.get("cluster") if isinstance(data, dict) else None
                if not isinstance(cluster, dict) or not cluster or cluster.get("name", self.cluster_name) != self.cluster_name:
                    raise InstallerError(f"Invalid DescribeCluster response for {self.cluster_name}.")
            self.cache["existing_cluster"] = cluster
        return self.cache["existing_cluster"]

    def stack_name(self, slot: str) -> str:
        return f"{self.name}-{slot}"

    def verify_cluster(self) -> None:
        """An EKS name (and therefore its ARN) can be reused after deletion."""
        if self.cloud.runner.dry_run:
            return
        expected = self.outputs.get("compute", {})
        current = self.existing_cluster(refresh=True)
        if (not current or not expected.get("ClusterArn") or not expected.get("ClusterEndpoint")
                or current.get("arn") != expected["ClusterArn"] or current.get("endpoint") != expected["ClusterEndpoint"]):
            raise InstallerError("The EKS cluster does not match the saved control plane.",
                                 "Check the account, region, cluster ARN and API endpoint before resuming.")

    @property
    def secret_arn(self) -> str:
        return self.cfg["secrets"]["arn"]

    def account_id(self) -> str:
        if "account_id" not in self.cache:
            data = self.cloud.aws_json("sts", "get-caller-identity")
            self.cache["account_id"] = data["Account"]
        return self.cache["account_id"]

    def role_arn(self, name: str) -> str | None:
        """Only an explicit NoSuchEntity means the IAM role does not exist."""
        try:
            data = self.cloud.aws_json("iam", "get-role", "--role-name", name)
        except CommandError as error:
            if error.stderr.startswith("NoSuchEntity") or "(NoSuchEntity)" in error.stderr:
                return None
            raise InstallerError(f"Cannot check role {name} with iam:GetRole.", error.stderr) from error
        except ValueError as error:
            raise InstallerError(f"Invalid GetRole response for {name}.") from error
        role = data.get("Role") if isinstance(data, dict) else None
        arn = role.get("Arn") if isinstance(role, dict) else None
        if (not isinstance(arn, str) or not arn.startswith("arn:") or not arn.endswith(f"/{name}")
                or f":iam::{self.account_id()}:role/" not in arn):
            raise InstallerError(f"Invalid GetRole response for {name}.")
        return arn

    def require_free_roles(self, names: list[str]) -> None:
        """Check named IAM resources only when their owning stack is being created."""
        for name in names:
            if self.role_arn(name):
                raise InstallerError(f"IAM role {name} already exists outside this installation.",
                                     "Check the AWS account and installation name. IAM roles are shared across regions.")

    def caller_principal(self) -> str | None:
        """IAM user or role ARN of whoever runs the installer, in the form EKS access entries accept.

        Sessions (`assumed-role/NAME/session`, including AWS IAM Identity Center and CloudShell) map to the role
        itself, with its real path, which only IAM knows. Returns None for the account root user, which EKS does
        not accept as a principal.
        """
        if "caller_principal" not in self.cache:
            data = self.cloud.aws_json("sts", "get-caller-identity")
            arn = data.get("Arn") if isinstance(data, dict) else None
            if not isinstance(arn, str) or not arn:
                raise InstallerError("Cannot determine the calling principal from sts:GetCallerIdentity.")
            principal: str | None = arn
            if ":assumed-role/" in arn:
                role = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
                principal = self.role_arn(role)
                if not principal:
                    raise InstallerError(f"Cannot grant EKS access because the calling role {role} no longer exists.",
                                         "Start a new session with an existing IAM role.")
            elif arn.endswith(":root"):
                principal = None
            self.cache["caller_principal"] = principal
        return self.cache["caller_principal"]

