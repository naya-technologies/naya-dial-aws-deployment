"""The subnets actually used by EKS, its endpoints and the sleep/wake worker."""

from __future__ import annotations

from functools import cached_property

from . import config
from .context import Context
from .errors import InstallerError
from .findings import warn

MIN_FREE_IPS = 64


def pod_ip_warnings(ctx: Context, subnet: str, free: int) -> list:
    if ctx.cfg["kubernetes"]["cni"] != "vpc-cni" or free >= MIN_FREE_IPS:
        return []
    return [warn("network", f"private subnet {subnet} has only {free} free IP addresses",
                 f"VPC CNI pods use VPC IPs. Aim for at least {MIN_FREE_IPS} free per subnet.")]


def _pick_two(subnets: dict, ids: list[str], kind: str) -> list[dict]:
    chosen = {}
    for subnet_id in ids:
        subnet = subnets[subnet_id]
        chosen.setdefault(subnet["AvailabilityZone"], subnet)
    if len(chosen) < 2:
        raise InstallerError(f"{kind} subnets must cover two different Availability Zones.")
    return list(chosen.values())[:2]


def associated_table(subnet: dict, tables: list[dict]) -> dict:
    """Only fall back to the VPC main table when there is no explicit association."""
    subnet_id = subnet["SubnetId"]
    pairs = [(table, a) for table in tables for a in table.get("Associations", [])]
    matches = [(t, a) for t, a in pairs if a.get("SubnetId") == subnet_id]
    if not matches:
        matches = [(t, a) for t, a in pairs if a.get("Main")]
    if len(matches) != 1 or matches[0][1].get("AssociationState", {}).get("State", "associated") != "associated":
        raise InstallerError(f"Cannot confirm an associated route table for {subnet_id}.",
                             "Check its explicit association or the VPC main table and ec2:DescribeRouteTables access.")
    return matches[0][0]


def default_route(table: dict) -> dict:
    return next((r for r in table.get("Routes", []) if r.get("DestinationCidrBlock") == "0.0.0.0/0"), {})


def private_egress(table: dict) -> bool:
    """A candidate route only. Private addresses cannot use an Internet Gateway directly."""
    route = default_route(table)
    return route.get("State") == "active" and (
        any(route.get(key) for key in ("NatGatewayId", "TransitGatewayId", "NetworkInterfaceId", "InstanceId", "CoreNetworkArn"))
        or route.get("GatewayId", "").startswith(("vgw-", "vpce-")))


class Vpc:
    def __init__(self, ctx: Context, vpc_id: str, private: list[str], public: list[str]):
        self.ctx, self.id = ctx, vpc_id
        self.filter = f"Name=vpc-id,Values={vpc_id}"
        data = ctx.cloud.aws_json("ec2", "describe-vpcs", "--vpc-ids", vpc_id)
        vpcs = (data or {}).get("Vpcs", [])
        if len(vpcs) != 1 or vpcs[0].get("VpcId") != vpc_id or not vpcs[0].get("OwnerId"):
            raise InstallerError(f"Cannot confirm VPC {vpc_id} and its owner in {ctx.region}.",
                                 "Check the VPC id, region, read permissions and the AWS RAM share.")
        self.owner = vpcs[0]["OwnerId"]
        subnets = self.describe_subnets(private + public)
        self.private = _pick_two(subnets, private, "private")
        self.public = _pick_two(subnets, public, "public") if public else []

        # The pod and Service ranges must also avoid secondary VPC ranges. Shared
        # VPC participants may only see the ranges of the selected subnets.
        ranges = [vpcs[0].get("CidrBlock")]
        ranges.extend(a.get("CidrBlock") for a in vpcs[0].get("CidrBlockAssociationSet", [])
                      if a.get("CidrBlockState", {}).get("State") not in ("failed", "disassociated"))
        ranges.extend(s.get("CidrBlock") for s in self.private + self.public)
        self.cidrs = tuple(dict.fromkeys(cidr for cidr in ranges if cidr))
        for cidr in self.cidrs:
            problems = config.vpc_cidr_problems(ctx.cfg["kubernetes"], cidr)
            if problems:
                raise InstallerError(f"VPC {self.id} ({cidr}): " + "; ".join(problems))

        data = ctx.cloud.aws_json("ec2", "describe-route-tables", "--filters", self.filter)
        tables = (data or {}).get("RouteTables", [])
        if not tables:
            raise InstallerError(f"Cannot read route tables for {vpc_id}.", "Check ec2:DescribeRouteTables access.")
        self.tables = {}
        for subnet in self.private + self.public:
            table = associated_table(subnet, tables)
            if table.get("VpcId") != self.id or table.get("OwnerId") != self.owner:
                raise InstallerError(f"Route table {table['RouteTableId']} does not belong to {vpc_id} and its owner.")
            self.tables[subnet["SubnetId"]] = table

    def describe_subnets(self, ids: list[str]) -> dict:
        data = self.ctx.cloud.aws_json("ec2", "describe-subnets", "--subnet-ids", *ids)
        subnets = {s["SubnetId"]: s for s in (data or {}).get("Subnets", [])}
        for subnet_id in ids:
            subnet = subnets.get(subnet_id, {})
            if subnet.get("VpcId") != self.id or subnet.get("OwnerId") != self.owner or subnet.get("State") != "available":
                raise InstallerError(f"Subnet {subnet_id} is unavailable or does not belong to {self.id} and its owner.")
        return subnets

    @property
    def private_tables(self) -> dict[str, dict]:
        return {s["SubnetId"]: self.tables[s["SubnetId"]] for s in self.private}

    @property
    def route_table_ids(self) -> list[str]:
        return list(dict.fromkeys(t["RouteTableId"] for t in self.private_tables.values()))

    @cached_property
    def endpoints(self) -> list[dict]:
        data = self.ctx.cloud.aws_json("ec2", "describe-vpc-endpoints", "--filters", self.filter)
        if not data or "VpcEndpoints" not in data:
            raise InstallerError(f"Cannot read VPC endpoints in {self.id}.", "Check ec2:DescribeVpcEndpoints access.")
        return [e for e in data["VpcEndpoints"] if e["State"] != "deleted" and e.get("VpcId") == self.id]


def inspect_vpc(ctx: Context, created: dict | None = None, *, refresh: bool = False) -> Vpc:
    """Use the same EC2 snapshot for preflight, power placement and stack parameters."""
    if created is None:
        network = ctx.cfg["network"]
        vpc_id, ids = network["vpc_id"], network["subnets"]
    else:
        vpc_id = created["VPCId"]
        ids = {"private": [created["PrivateSubnet1Id"], created["PrivateSubnet2Id"]]}
    cache = ctx.cache.setdefault("vpcs", {})
    if refresh or vpc_id not in cache:
        cache[vpc_id] = Vpc(ctx, vpc_id, ids["private"], ids.get("public", []))
    return cache[vpc_id]
