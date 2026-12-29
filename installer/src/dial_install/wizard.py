"""`dial-install init`: ask a few questions, write dial.yaml (and the secret template)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import yaml

from . import config, releases, secrets as secrets_mod
from .errors import InstallerError
from .network import associated_table, default_route, private_egress

Ask = Callable[[str], str]
Say = Callable[[str], None]

SECRETS_FILE = "dial-secrets.json"
_PLACEHOLDER_ARN = "TODO: paste the ARN printed by the create-secret command"


def _flows_backend_host(flows: str) -> str:
    """Legacy releases derive the API hostname from the standalone editor."""
    label, _, rest = flows.partition(".")
    label = "flows-core" + label[len("flows"):] if label.startswith("flows") else f"{label}-core"
    return f"{label}.{rest}"


class Wizard:
    def __init__(self, ask: Ask = input, say: Say = print,
                 check_release: Callable[[str, str], dict | str | None] | None = None,
                 inspect_vpc: Callable[[str, str], list[dict] | None] | None = None) -> None:
        self._inspect_vpc = inspect_vpc                # (region, VPC id) -> its subnets with `public`, or None
        self.region = ""
        self._check_release = check_release            # selected chart manifest or a diagnostic
        self.manifest: dict | None = None
        self._ask = ask
        self.say = say
        self.cni = "vpc-cni"

    # ---- primitives ---------------------------------------------------------
    def text(self, question: str, default: str = "", pattern: str | None = None, hint: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        while True:
            answer = self._ask(f"? {question}{suffix}: ").strip() or default
            if not answer:
                self.say("  A value is required.")
            elif pattern and not re.fullmatch(pattern, answer):
                self.say(f"  That does not look right. {hint}".rstrip())
            else:
                return answer

    def optional(self, question: str) -> str:
        return self._ask(f"? {question} (Enter to skip): ").strip()

    def choice(self, question: str, options: list[str], default: int = 1) -> int:
        self.say(f"? {question}")
        for number, label in enumerate(options, 1):
            self.say(f"    {number}) {label}")
        while True:
            answer = self._ask(f"  Choose 1-{len(options)} [{default}]: ").strip() or str(default)
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return int(answer)
            self.say("  Please enter one of the numbers shown.")

    def yes_no(self, question: str, default: bool) -> bool:
        hint = "Y/n" if default else "y/N"
        while True:
            answer = self._ask(f"? {question} [{hint}]: ").strip().lower()
            if not answer:
                return default
            if answer in ("y", "yes", "n", "no"):
                return answer in ("y", "yes")
            self.say("  Enter yes or no, or press Enter for the default.")

    # ---- the questionnaire --------------------------------------------------
    def run(self) -> dict:
        say = self.say
        say("DIAL installer: answer a few questions and dial.yaml will be written for you.\n")
        answers: dict = {"apiVersion": "dial/v1"}
        answers["name"] = self.text("Installation name (short, lowercase)", "dial", r"[a-z][a-z0-9-]{1,20}",
                                    "Use 2-21 lowercase letters, digits or dashes.")
        region_default = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
        answers["aws"] = {"region": self.text("AWS region", region_default, r"[a-z]{2}(-[a-z]+)+-[0-9]")}

        answers["release"] = self._release(answers["aws"]["region"])
        services = config.domain_services(self.manifest or {})
        if "flows" in services:
            services = tuple(service for service in services if service != "flows-core")

        domain: dict = {"base": self.text("Base domain (chat., admin., core. ... are created under it)",
                                          pattern=r"[a-z0-9.-]+\.[a-z]{2,}", hint="Example: dial.example.com")}
        say("\nEvery service gets its own host name (the DNS records you create later). Proposed:")
        for service in services:
            say(f"  {service:<9} {service}.{domain['base']}")
        if not self.yes_no("Keep these host names?", True):
            hosts = {}
            for service in services:
                name = self.text(f"Host name for {service} (a short name like {service}-dt is enough; {domain['base']} is added)",
                                 f"{service}.{domain['base']}")
                hosts[service] = name if "." in name else f"{name}.{domain['base']}"
            if "flows" in hosts:
                hosts["flows-core"] = _flows_backend_host(hosts["flows"])
            domain["hosts"] = hosts
        domain["certificate_arn"] = self.text(
            "ACM certificate ARN (must be ISSUED and cover all host names)",
            pattern=r"arn:aws[a-z-]*:acm:[a-z0-9-]+:\d{12}:certificate/.+",
            hint="It looks like arn:aws:acm:<region>:<account>:certificate/<id>")
        answers["domain"] = domain

        self.cni = "cilium" if self.choice(
            "Network plugin of the cluster",
            ["Amazon VPC CNI (default)", "Cilium (overlay network: pods do not use VPC addresses, so a /24 VPC is enough)"]) == 2 else "vpc-cni"
        if self.cni == "cilium":
            answers["cni"] = "cilium"
        self.region = answers["aws"]["region"]
        answers["network"] = self._network()
        say("  The EKS cluster API is private even with an internet-facing load balancer. "
            "Finish installation and run kubectl from the VPC or a connected network. "
            "To enable public API access, set kubernetes.public_endpoint to true in dial.yaml.")
        answers["identity"] = self._identity()
        auth = self.choice("How does DIAL Admin sign in to the database?",
                           ["Password (simple)", "Its IAM role (no password, short-lived tokens)"])
        answers["database"], answers["sizing"] = self._infrastructure("iam" if auth == 2 else "password")
        features: dict = {}
        if not self.yes_no("Install analytics (Superset, Grafana)?", True):
            features["analytics"] = False
        if self.yes_no("Support the DIAL Desktop application (adds a sign-in client for it)?", False):
            features["desktop_app"] = True
        if features:
            answers["features"] = features
        answers["power"] = self._power()
        if not self.yes_no("Copy the product images into your own private ECR (recommended)?", True):
            answers["registry"] = {"provider": "public"}

        if not self.yes_no("Keep the default names of the user and developer groups? The administrator group is FULL_ADMIN.", True):
            answers["groups"] = {level: self.text(f"Name of the {level} group", level, r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}",
                                                  "Letters, digits and _ . @ - only.")
                                 for level in ("user", "developer")}

        secret_arn = self.optional("ARN of the Secrets Manager secret, if you already created it")
        answers["secrets"] = {"arn": secret_arn or _PLACEHOLDER_ARN}
        return answers

    def _quantity(self, question: str, default: int | float, rule: dict, *,
                  minimum: int | float = 0, maximum: int | None = None) -> int | float:
        """Use the dial.yaml bounds and the preceding answers for the range of this field."""
        low = max(rule["minimum"], minimum)
        high = rule.get("maximum", maximum)
        default = max(default, low)
        if high is not None:
            default = min(default, high)
        acu = rule["type"] == "number"
        pattern = r"[0-9]+(?:\.[05]0*)?" if acu else r"[0-9]+"
        hint = "Use increments of 0.5 ACU." if acu else "Use a whole number."
        while True:
            answer = self.text(question, str(default), pattern, hint)
            try:
                value = float(answer) if "." in answer else int(answer)
            except ValueError:
                self.say("  Enter a smaller number.")
                continue
            if value < low:
                self.say(f"  Enter at least {low}.")
            elif high is not None and value > high:
                self.say(f"  Enter at most {high}.")
            else:
                return value

    def _infrastructure(self, auth: str) -> tuple[dict, dict]:
        release = releases.merge(releases.load_defaults(), self.manifest or {})
        db = {"auth": auth, **{k: release["database"][k] for k in ("min_capacity", "max_capacity")}}
        if release["database"].get("engine_version"):
            db["engine_version"] = release["database"]["engine_version"]
        groups = config.node_group_defaults(release, self.cni)
        self._show_infrastructure(db, groups)
        if self.yes_no("Would you like to change these settings?", False):
            while True:
                self._edit_infrastructure(db, groups, release)
                self._show_infrastructure(db, groups)
                if self.yes_no("Use these settings?", True):
                    break
        return db, {"node_groups": groups}

    def _show_infrastructure(self, db: dict, groups: dict) -> None:
        self.say("\nInfrastructure configuration")
        self.say(f"  Aurora PostgreSQL   {db.get('engine_version', 'from selected release (unverified)')}")
        self.say(f"  Minimum ACU         {db['min_capacity']}")
        self.say(f"  Maximum ACU         {db['max_capacity']}")
        self.say("\n  EKS node groups")
        self.say("  Group      Instance type      Min   Desired   Max")
        for name in config.NODE_GROUPS:
            group = groups[name]
            self.say(f"  {name.title():<10} {group['instance_type']:<17} {group['min']:>4}"
                     f" {group['desired']:>9} {group['max']:>5}")
        self.say(f"\n  Core disk size      {groups['core']['disk_gb']} GiB\n")

    def _edit_infrastructure(self, db: dict, groups: dict, release: dict) -> None:
        schema = config.load_schema()
        database = schema["properties"]["database"]["properties"]
        node = schema["$defs"]["nodegroup"]["properties"]
        self.say("\nAurora PostgreSQL")
        while True:
            if "engine_version" in db:
                version = self.text("PostgreSQL engine version", db["engine_version"])
            else:
                version = self.optional("PostgreSQL engine version from the release or an override")
            if not version:
                break
            if re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version):
                db["engine_version"] = version
                break
            self.say("  Enter a PostgreSQL version such as 17.9.")
        db["min_capacity"] = self._quantity("Minimum capacity (ACU)", db["min_capacity"], database["min_capacity"])
        db["max_capacity"] = self._quantity("Maximum capacity (ACU)", db["max_capacity"], database["max_capacity"],
                                            minimum=db["min_capacity"])

        # Each remaining group needs one worker at startup with the wizard's sleep/wake settings.
        remaining = config.cilium_node_capacity(release["cilium"]) if self.cni == "cilium" else None
        for index, name in enumerate(config.NODE_GROUPS):
            self.say(f"\n{name.title()} node group")
            group = groups[name]
            group["instance_type"] = self.text("Instance type", group["instance_type"],
                                               r"[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*",
                                               "Enter an EC2 instance type such as m6i.2xlarge.")
            limit = None if remaining is None else remaining - (len(config.NODE_GROUPS) - index - 1)
            group["min"] = self._quantity("Minimum nodes", group["min"], node["min"], maximum=limit)
            group["desired"] = self._quantity("Desired nodes", group["desired"], node["desired"],
                                              minimum=max(1, group["min"]), maximum=limit)
            group["max"] = self._quantity("Maximum nodes", group["max"], node["max"], minimum=group["desired"])
            if remaining is not None:
                remaining -= group["desired"]
            if name == "core":
                group["disk_gb"] = self._quantity("Disk size (GiB)", group["disk_gb"], node["disk_gb"])

    def _network(self) -> dict:
        kind = self.choice("Network", ["Create a new VPC", "Use an existing VPC owned by this account",
                                       "Use a VPC shared with this account (AWS RAM)"])
        network: dict = {"provider": ["create", "existing-vpc", "shared-vpc"][kind - 1]}
        has_public = True
        if kind == 1:
            network["cidr"] = self._vpc_range()
            has_public = self.yes_no("Will the VPC have public subnets (for an internet-facing load balancer, and NAT to the internet)?", True)
            if not has_public:
                network["public_subnets"] = False
            if not self.yes_no("Split the range into subnets automatically (recommended)?", True):
                kinds = ("public", "private") if has_public else ("private",)
                network["subnet_cidrs"] = {
                    kind: [self._subnet_range(f"{kind.title()} subnet {n} CIDR") for n in (1, 2)] for kind in kinds
                }
        else:
            network["vpc_id"] = self.text("VPC id", pattern=r"vpc-[0-9a-f]+", hint="Example: vpc-0123456789abcdef0")
            found = self._inspect_vpc(self.region, network["vpc_id"]) if self._inspect_vpc else None
            has_public = self._pick_subnets(network, found)
        if kind == 1 and not has_public:
            network["create_vpc_endpoints"] = True
            self.say("  This VPC has no internet gateway and no NAT, so the installer will create VPC endpoints for AWS services. "
                     "Your network must provide other outbound access, including to the Cognito sign-in domain.")
        elif kind == 3:
            network["create_vpc_endpoints"] = False
            self.say("  Only the VPC owner can manage endpoints in a shared VPC. Ask them to provide access to AWS services.")
        else:
            if kind == 2:
                self.say("  Choose Yes to reuse working customer endpoints and create only the missing ones. "
                         "Choose No if your network team provides all required endpoints or outbound access. "
                         "Customer endpoints stay under your control. Review the decisions in plan.")
            network["create_vpc_endpoints"] = self.yes_no("Create VPC endpoints for private access to AWS services?", default=kind == 1)
        if has_public:
            exposure = self.choice("Load balancer", ["Internal (private)", "Internet-facing (public)"])
            network["exposure"] = "internal" if exposure == 1 else "public"
        else:
            self.say("  Using an internal load balancer. An internet-facing one needs public subnets in two Availability Zones.")
            network["exposure"] = "internal"
        while True:
            raw = self.text("Networks allowed to reach the application on HTTPS (CIDRs, comma separated, up to 5)", "0.0.0.0/0")
            cidrs = [part.strip() for part in raw.split(",")]
            try:
                for cidr in cidrs:
                    config.ipv4_cidr(cidr)
            except ValueError:
                self.say("  Enter IPv4 CIDRs such as 10.0.0.0/8.")
                continue
            if 1 <= len(cidrs) <= 5:
                break
            self.say("  Enter between 1 and 5 networks.")
        if cidrs != ["0.0.0.0/0"]:
            network["allowed_cidrs"] = cidrs
        return network

    def _pick_subnets(self, network: dict, found: list[dict] | None) -> bool:
        """Use the same ID checks for manual entry and overrides of the proposed subnets."""
        if found is not None:
            self.say("\n  Available IPv4 subnets with usable routes:")
            for subnet in sorted(found, key=lambda s: (s["public"], s["zone"], s["id"])):
                self.say(f"    {subnet['id']:<26} {'public ' if subnet['public'] else 'private'}  {subnet['zone']:<12} "
                         f"{subnet['cidr']:<18} {subnet['free']} free  {subnet['name']}".rstrip())

        def choose(public: bool, exclude: list[str] | None = None) -> list[str]:
            question = ("Public subnet ids, needed only for an internet-facing load balancer" if public else
                        "Private subnet ids (two Availability Zones)") + " (comma separated)"
            zones = {}
            proposal = {}
            if found is not None:
                for subnet in sorted(found, key=lambda s: -s["free"]):
                    if subnet["public"] == public:
                        zones[subnet["id"]] = subnet["zone"]
                        proposal.setdefault(subnet["zone"], subnet["id"])
                if len(proposal) < 2:
                    if public:
                        return []
                    raise InstallerError("This VPC needs available private IPv4 subnets in two Availability Zones.")
            default = ",".join(list(proposal.values())[:2])
            while True:
                answer = self.optional(question) if public and found is None else self.text(question, default)
                if not answer:
                    return []
                ids = [part.strip() for part in answer.split(",")]
                if len(ids) < 2 or len(set(ids)) != len(ids) or not all(re.fullmatch(r"subnet-[0-9a-f]+", i) for i in ids):
                    self.say("  Enter at least two distinct subnet ids like subnet-0123456789abcdef0, separated by commas.")
                elif exclude and set(ids).intersection(exclude):
                    self.say("  Public and private subnets must be different.")
                elif zones and (not all(i in zones for i in ids) or len({zones[i] for i in ids}) < 2):
                    self.say("  Choose listed subnets of the requested type in two different Availability Zones.")
                else:
                    return ids

        private = choose(False)
        public = choose(True, private)
        network["subnets"] = {"private": private}
        if public:
            network["subnets"]["public"] = public
        return bool(public)

    def _subnet_range(self, question: str) -> str:
        while True:
            cidr = self.text(question)
            try:
                net = config.ipv4_cidr(cidr)
            except ValueError:
                self.say("  Enter an IPv4 subnet CIDR such as 10.20.0.0/24.")
                continue
            if config.MAX_PREFIX <= net.prefixlen <= config.MIN_SUBNET_PREFIX:
                return cidr
            self.say(f"  An AWS subnet must be between /{config.MAX_PREFIX} and /{config.MIN_SUBNET_PREFIX}.")

    def _vpc_range(self) -> str:
        """The range of the new VPC: /24 or larger with Cilium, /22 or larger without. No default: it must not overlap the
        customer's own networks, and only the customer knows them."""
        smallest = config.MIN_PREFIX[self.cni]
        while True:
            cidr = self.text(f"VPC range (IPv4 CIDR) for the new network, /{config.MAX_PREFIX} to /{smallest} (for example 10.20.0.0/22); it must not "
                             "overlap your corporate network, VPN or any network that connects to DIAL",
                             pattern=r"\d+\.\d+\.\d+\.\d+/\d+", hint="It looks like 10.20.0.0/22")
            try:
                net = config.ipv4_cidr(cidr)
            except ValueError:
                try:
                    fixed = ipaddress.ip_network(cidr, strict=False)
                    self.say(f"  {cidr} is not the start of a range; the range that contains it starts at {fixed}. Try {fixed}.")
                except ValueError:
                    self.say(f"  {cidr} is not a valid range.")
                continue
            if net.prefixlen < config.MAX_PREFIX:
                self.say(f"  /{net.prefixlen} is too large. The largest AWS VPC range is /{config.MAX_PREFIX}.")
                continue
            if net.prefixlen > smallest:
                self.say(f"  /{net.prefixlen} is too small; use /{smallest} or larger"
                         + ("" if self.cni == "cilium" else " (or choose Cilium, which needs only a /24)") + ".")
                continue
            return cidr

    def _release(self, region: str) -> str:
        """The release is named by the person (as the AWS Marketplace page of the product shows it) and checked there. The
        registry of the listing does not allow subscribers to list versions, so nothing is offered, remembered or guessed."""
        self.say("\nWhich DIAL version? Type it as the product page in AWS Marketplace shows it (for example v202611.1).")
        while True:
            typed = self.text("DIAL version to install", pattern=r"v?[0-9]{4}(\.[0-9]{1,2}\.[0-9]+|[0-9]{2}\.[0-9]+)(-[A-Za-z0-9.]+)?",
                              hint="It looks like v202611.1")
            release = releases.normalize(typed)
            checked = self._check_release(region, release) if self._check_release else None
            problem = checked if isinstance(checked, str) else None
            self.manifest = releases.load_bundled(release) or (checked if isinstance(checked, dict) else None)
            if not problem:
                self.say(f"  version {typed} exists in the AWS Marketplace listing (chart {release})")
                return release
            self.say(f"  Could not confirm {release} in the AWS Marketplace listing:\n    " + problem.replace("\n", "\n    "))
            if self.yes_no("Use it anyway?", False):
                return release

    def _power(self) -> dict:
        """The sleep / wake state machines are always created; the schedule is optional."""
        if not self.yes_no("Put the environment to sleep and wake it up automatically on a schedule (saves cost)?", False):
            return {}
        clock, hint = r"([01][0-9]|2[0-3]):[0-5][0-9]", "Use HH:MM, for example 19:30."
        return {"schedule": {
            "sleep": self.text("Time to go to sleep", "19:30", clock, hint),
            "wake": self.text("Time to wake up", "08:40", clock, hint),
            "days": self.text("On which days (cron style)", "SUN-THU",
                              r"(SUN|MON|TUE|WED|THU|FRI|SAT)(-(SUN|MON|TUE|WED|THU|FRI|SAT))?(,(SUN|MON|TUE|WED|THU|FRI|SAT)(-(SUN|MON|TUE|WED|THU|FRI|SAT))?)*",
                              "For example SUN-THU, MON-FRI or MON,WED,FRI."),
            "timezone": self.text("Time zone", "Asia/Jerusalem", r"[A-Za-z_]+(/[A-Za-z0-9_+-]+)*", "For example Asia/Jerusalem or UTC."),
        }}

    def _identity(self) -> dict:
        kind = self.choice("How do users sign in?", ["Amazon Cognito users", "SAML (your identity provider, through Cognito)"])
        if kind == 1:
            return {}
        provider = self.text("Name for the identity provider", "CorporateIdP", r"(?i)(?!cognito$)[A-Za-z0-9_.-]{1,32}",
                             "Use 1-32 letters, digits, periods, underscores or dashes. COGNITO is reserved.")
        url = self.text("SAML metadata URL", pattern=r"https://.+", hint="It must start with https://")
        signout = self.yes_no("Sign users out of the identity provider too?", False)
        self.say("DIAL receives every group name from this SAML provider. Names such as admin or FULL_ADMIN can grant "
                 "administrative access. Check the groups your provider sends.")
        self.say("Enter the exact GroupName for each additional DIAL role. Leave unused levels blank.")
        pattern = config.load_schema()["$defs"]["samlGroup"]["pattern"]
        mapping = {}
        while not mapping:
            for level in ("user", "developer", "admin"):
                while group := self.optional(f"IdP group for DIAL {level}"):
                    if not re.fullmatch(pattern, group):
                        self.say("  Use up to 256 characters without brackets or control characters.")
                    elif group.casefold() in {name.casefold() for name in mapping.values()}:
                        self.say("  That group already has a permission level.")
                    else:
                        mapping[level] = group
                        break
            if not mapping:
                self.say("  Map at least one IdP group.")
        return {
            "provider": "cognito-saml",
            "saml": {
                "provider_name": provider,
                "metadata_url": url,
                "idp_signout": signout,
                "group_mapping": mapping,
            },
        }


# ---- file output --------------------------------------------------------------
def _yaml_value(value: str | list[str]) -> str:
    """Keep typed strings (including 'no', 'on' and numeric group names) on a single YAML line."""
    return yaml.safe_dump(value, default_style='"', default_flow_style=True, allow_unicode=True, width=float("inf")).strip()


def render_config(answers: dict) -> str:
    """dial.yaml text with comments (hand-written so every setting is explained)."""
    domain = answers["domain"]
    network = answers["network"]
    lines = [
        "# DIAL installation config. Generated by `./dial-install init`; safe to edit by hand.",
        "# Check it with:  ./dial-install check",
        "",
        "apiVersion: dial/v1",
        f"name: {_yaml_value(answers['name'])}                       # prefix of all AWS resource names",
        "",
        f"release: {_yaml_value(answers['release'])}              # every component version comes from this release",
        "",
        "aws:",
        f"  region: {_yaml_value(answers['aws']['region'])}",
        "",
        "domain:",
        f"  base: {_yaml_value(domain['base'])}        # chat.<base>, admin.<base>, core.<base>, ...",
        f"  certificate_arn: {_yaml_value(domain['certificate_arn'])}",
    ]
    if "hosts" in domain:
        lines.append("  hosts:                          # full host names; override any service")
        lines += [f"    {service}: {_yaml_value(host)}" for service, host in domain["hosts"].items()]
    lines += [
        "",
        "secrets:",
        "  # Create it with the command printed by `init`, then paste the ARN it returns.",
        f"  arn: {_yaml_value(answers['secrets']['arn'])}",
        "",
        "network:",
        f"  provider: {network['provider']}               # create | existing-vpc | shared-vpc",
    ]
    if network.get("public_subnets") is False:
        lines.append("  public_subnets: false")
    for key in ("cidr", "vpc_id"):
        if key in network:
            lines.append(f"  {key}: {_yaml_value(network[key])}")
    for key in ("subnet_cidrs", "subnets"):
        if key in network:
            lines.append(f"  {key}:")
            for kind, values in network[key].items():
                lines.append(f"    {kind}: {_yaml_value(values)}")
    lines.append(f"  create_vpc_endpoints: {str(network['create_vpc_endpoints']).lower()}      # create missing endpoints and keep customer endpoints unchanged")
    lines.append(f"  exposure: {network['exposure']}                # internal | public")
    if "allowed_cidrs" in network:
        lines.append(f"  allowed_cidrs: {_yaml_value(network['allowed_cidrs'])}")

    identity = answers["identity"]
    group_names = answers.get("groups")
    if identity or group_names:
        lines += ["", "identity:"]
    if identity:
        saml = identity["saml"]
        lines += [
            "  provider: cognito-saml",
            "  saml:",
            f"    provider_name: {_yaml_value(saml['provider_name'])}",
            f"    metadata_url: {_yaml_value(saml['metadata_url'])}",
            f"    idp_signout: {str(saml['idp_signout']).lower()}",
            "    group_mapping:                # DIAL level to exact SAML GroupName",
        ]
        lines += [f"      {level}: {_yaml_value(name)}" for level, name in saml["group_mapping"].items()]
    if group_names:
        lines += ["  groups:                         # Cognito groups of the permission levels; users inherit their permissions"]
        lines += [f"    {level}: {_yaml_value(name)}" for level, name in group_names.items()]
    lines += ["", "kubernetes:", "  public_endpoint: false          # private EKS API, independent of the load balancer"]
    if answers.get("cni") == "cilium":
        lines.append("  cni: cilium                     # overlay network; pods do not use VPC addresses")
    db = answers["database"]
    lines += ["", "database:", f"  auth: {db['auth']}              # password | iam"]
    if "engine_version" in db:
        lines.append(f"  engine_version: {_yaml_value(db['engine_version'])}")
    lines += [f"  min_capacity: {db['min_capacity']}", f"  max_capacity: {db['max_capacity']}",
              "", "sizing:", "  node_groups:"]
    for name in config.NODE_GROUPS:
        group = answers["sizing"]["node_groups"][name]
        lines += [f"    {name}:", f"      instance_type: {_yaml_value(group['instance_type'])}",
                  f"      min: {group['min']}", f"      desired: {group['desired']}", f"      max: {group['max']}"]
        if name == "core":
            lines.append(f"      disk_gb: {group['disk_gb']}")
    if answers.get("features"):
        features = answers["features"]
        lines += ["", "features:"]
        if "analytics" in features:
            lines.append("  analytics: false")
        if features.get("desktop_app"):
            lines.append("  desktop_app: true               # the DIAL Desktop application can sign in (Cognito app client nayadial://)")
    schedule = (answers.get("power") or {}).get("schedule")
    if schedule:
        lines += ["", "power:                            # sleep / wake: the state machines <name>-sleep and <name>-wake always exist",
                  "  schedule:",
                  *(f"    {key}: {_yaml_value(schedule[key])}" for key in ("sleep", "wake", "days", "timezone"))]
    if answers.get("registry"):
        lines += ["", "registry:", "  provider: public                # pull images directly from the AWS Marketplace registry"]
    lines += [
        "",
        "# More options (Kubernetes version, backups and deletion protection): see docs/CONFIGURATION.md",
        "",
    ]
    return "\n".join(lines)


def create_secret_in_aws(name: str, region: str, values: dict, profile: str | None = None) -> str | None:
    """Create the Secrets Manager secret and return its ARN, or None when that is not possible from here.
    The values travel over stdin, so they never appear in a process list or on disk."""
    command = ["aws", "secretsmanager", "create-secret", "--name", f"dial/{name}", "--secret-string", "file:///dev/stdin",
               "--region", region, "--query", "ARN", "--output", "text"]
    if profile:
        command += ["--profile", profile]
    try:
        result = subprocess.run(command, input=json.dumps(values), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    arn = result.stdout.strip()
    return arn if result.returncode == 0 and arn.startswith("arn:") else None


def inspect_vpc_in_aws(region: str, vpc_id: str, profile: str | None = None) -> list[dict] | None:
    """The subnets of a VPC, each marked public when its route table leads to an internet gateway. None when it cannot be read."""
    def read(*args: str) -> dict | None:
        command = ["aws", "ec2", *args, "--region", region, "--output", "json", *(["--profile", profile] if profile else [])]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            return json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    flt = f"Name=vpc-id,Values={vpc_id}"
    subnets, tables = read("describe-subnets", "--filters", flt), read("describe-route-tables", "--filters", flt)
    if not subnets or not tables or not tables.get("RouteTables"):
        return None
    return classify_subnets(subnets.get("Subnets", []), tables["RouteTables"])


def classify_subnets(subnets: list[dict], tables: list[dict]) -> list[dict]:
    available = []
    for subnet in subnets:
        if subnet.get("State") != "available" or not subnet.get("CidrBlock") or not subnet.get("AvailableIpAddressCount"):
            continue
        table = associated_table(subnet, tables)
        route = default_route(table)
        public = route.get("State") == "active" and route.get("GatewayId", "").startswith("igw-")
        if route and not public and not private_egress(table):
            continue
        available.append({"id": subnet["SubnetId"], "zone": subnet["AvailabilityZone"], "cidr": subnet["CidrBlock"],
                          "free": subnet["AvailableIpAddressCount"], "public": public,
                          "name": next((t["Value"] for t in subnet.get("Tags", []) if t["Key"] == "Name"), "")})
    return available


def _validated_config(answers: dict, path: Path, release: dict) -> str:
    text = render_config(answers)
    raw = config.parse_yaml(text, path)
    if answers["secrets"]["arn"] == _PLACEHOLDER_ARN and raw.get("secrets") == {"arn": _PLACEHOLDER_ARN}:
        # Only the ARN is pending. Validate the rest of the actual rendered YAML
        # against the intended secret location, then check the returned ARN too.
        certificate = answers["domain"]["certificate_arn"].split(":")
        if len(certificate) >= 5:
            raw["secrets"]["arn"] = (f"arn:{certificate[1]}:secretsmanager:{answers['aws']['region']}:"
                                     f"{certificate[4]}:secret:dial/{answers['name']}")
    config.validate_raw(raw, path)
    problems = config.semantic_errors(config.resolve(raw, release))
    if problems:
        raise InstallerError("Invalid installation settings:\n  - " + "\n  - ".join(problems),
                             "Run init again and correct these answers.")
    return text


def write_outputs(answers: dict, directory: Path, say: Say, create_secret=None, *, manifest: dict | None = None) -> None:
    config_path = directory / "dial.yaml"
    secret_path = directory / SECRETS_FILE
    pending = answers["secrets"]["arn"] == _PLACEHOLDER_ARN
    targets = (config_path, secret_path) if pending else (config_path,)
    for path in targets:
        if os.path.lexists(path):
            raise InstallerError(f"{path} already exists.", "Keep the original files safe and run init in an empty directory.")

    manifest = releases.load_bundled(answers["release"]) or manifest
    if manifest is None:
        # The user explicitly chose to continue without access to an unbundled release.
        say("  Release manifest unavailable. Run check to verify version-specific settings before installing.")
        manifest = {"release": answers["release"], "kubernetes": {"default_version": None}, "database": {"engine_version": None}}
    release = releases.merge(releases.load_defaults(), manifest)
    text = _validated_config(answers, config_path, release)
    name, region = answers["name"], answers["aws"]["region"]
    manual_instructions = None
    try:
        with tempfile.TemporaryDirectory(dir=directory, prefix=".dial-init-") as staging:
            stage = Path(staging)
            staged_config = stage / config_path.name
            staged_config.write_text(text, encoding="utf-8")
            if pending:
                values = secrets_mod.generate()
                arn = create_secret(name, region, values) if create_secret else None
                if arn:
                    say(f"\nCreated the secret dial/{name} in AWS Secrets Manager. If interrupted, use its ARN when rerunning init.")
                    answers["secrets"]["arn"] = arn
                    staged_config.write_text(_validated_config(answers, config_path, release), encoding="utf-8")
                else:
                    manual_instructions = write_secrets_file(stage, name, region, values)

            # Link only complete files, never replacing a file another process created during init.
            try:
                if manual_instructions:
                    os.link(stage / SECRETS_FILE, secret_path)
                os.link(staged_config, config_path)
            except (OSError, KeyboardInterrupt):
                if (manual_instructions and secret_path.is_file() and secret_path.samefile(stage / SECRETS_FILE)
                        and not (config_path.is_file() and config_path.samefile(staged_config))):
                    secret_path.unlink()
                raise
    except OSError as error:
        raise InstallerError(f"Cannot write installation files in {directory}: {error.strerror}",
                             "Check directory permissions and existing files before running init again.") from error
    say(f"\nWrote {config_path}")
    if manual_instructions:
        say("\nCould not create the secret from here. Follow these manual steps.")
        say(manual_instructions)
    say("\nNext: ./dial-install check")


def write_secrets_file(directory: Path, name: str, region: str, values: dict | None = None) -> str:
    path = directory / SECRETS_FILE
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise InstallerError(f"{path} already exists.", "Keep the original file safe and use an empty directory.") from error
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(values or secrets_mod.generate(), stream, indent=2)
        stream.write("\n")
    return (
        f"\nWrote {SECRETS_FILE} (permissions 600) with random values for every secret DIAL needs.\n"
        "Create the secret in your AWS account:\n\n"
        f"  {secrets_mod.create_command(name, region, SECRETS_FILE)}\n\n"
        f"Then DELETE {SECRETS_FILE} and paste the ARN from the command output into dial.yaml (secrets.arn).\n"
        "Never change these values after DIAL is installed: stored data would become unreadable."
    )
