"""List AWS resources that remote may have created, or that relate to an instance.

remote marks most of what it creates, but not the volumes of instances it launches, and older
versions marked only security groups, alarms and schedules. So every instance, volume, snapshot,
AMI, launch template and Elastic IP the account owns is listed, and the "Why" column says how
sure the link is.
"""

import re
from collections.abc import Callable
from typing import Any, cast

import typer
from rich.markup import escape

from remote.exceptions import AWSServiceError
from remote.scheduler import list_schedules, parse_schedule_name
from remote.utils import (
    console,
    create_table,
    extract_tags_dict,
    get_cloudwatch_client,
    get_ec2_client,
    get_status_style,
    handle_aws_errors,
    handle_cli_errors,
    is_managed_by_remote,
    print_info,
    print_warning,
    styled_column,
)

# Broader than the auto-shutdown prefix: older versions used other alarm names
MARKER_PREFIX = "remotepy-"
CREATED = "created by remote"
POSSIBLE = "possible"
EXTANT_STATES = ["pending", "running", "stopping", "stopped"]

Resource = dict[str, Any]
Row = list[str]


def _fetch(client: Any, service: str, operation: str, key: str, **kwargs: Any) -> list[Resource]:
    """Return every item under `key` from all pages of an AWS list operation."""
    with handle_aws_errors(service, operation):
        pages = client.get_paginator(operation).paginate(**kwargs)
        return [item for page in pages for item in page[key]]


def _name(resource: Resource) -> str:
    return extract_tags_dict(resource.get("Tags")).get("Name", "-")


def _link(instance_id: str | None, instances: dict[str, Resource], why: str) -> tuple[str, str]:
    """Return the (Instance, Why) cells for a resource tied to at most one instance."""
    if not instance_id:
        return "-", POSSIBLE
    if instance_id not in instances:
        return instance_id, f"{POSSIBLE}, instance gone"
    name = _name(instances[instance_id])
    return (name if name != "-" else instance_id), why


def _marked(instance_id: str | None, instances: dict[str, Resource]) -> tuple[str, str]:
    """Return the (Instance, Why) cells for a resource that remote definitely created."""
    instance, _ = _link(instance_id, instances, CREATED)
    gone = instance_id is not None and instance_id not in instances
    return instance, f"{CREATED}, instance gone" if gone else CREATED


def _credit(resource: Resource, link: tuple[str, str]) -> tuple[str, str]:
    """Return the link, saying remote created the resource if its tags show that."""
    instance, why = link
    if not is_managed_by_remote(resource):
        return link
    if why.startswith(POSSIBLE):
        return instance, why.replace(POSSIBLE, CREATED, 1)
    return instance, f"{CREATED}, {why}"


def _instance_rows(instances: dict[str, Resource]) -> list[Row]:
    return [
        [
            "Instance",
            iid,
            _name(i),
            i["State"]["Name"],
            *_credit(i, _link(iid, instances, POSSIBLE)),
        ]
        for iid, i in instances.items()
    ]


def _attached_instance(volume: Resource) -> str | None:
    """Return the attached instance's ID, which AWS omits for volumes its services manage."""
    return next((a["InstanceId"] for a in volume.get("Attachments", []) if "InstanceId" in a), None)


def _volume_rows(volumes: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    rows = []
    for volume in volumes:
        link = _link(_attached_instance(volume), instances, "attached")
        rows.append(["Volume", volume["VolumeId"], _name(volume), volume["State"], *link])
    return rows


def _source_instance(snapshot: Resource) -> str | None:
    """Return the instance ID that AWS records on snapshots made by CreateImage."""
    match = re.match(r"Created by CreateImage\((i-[0-9a-f]+)\)", snapshot.get("Description", ""))
    return match.group(1) if match else None


def _snapshot_rows(
    snapshots: list[Resource], volumes: list[Resource], instances: dict[str, Resource]
) -> list[Row]:
    attached = {v["VolumeId"]: _attached_instance(v) for v in volumes}
    rows = []
    for snapshot in snapshots:
        instance_id = attached.get(snapshot.get("VolumeId", "")) or _source_instance(snapshot)
        link = _link(instance_id, instances, "snapshot of its volume")
        rows.append(
            [
                "Snapshot",
                snapshot["SnapshotId"],
                _name(snapshot),
                snapshot["State"],
                *_credit(snapshot, link),
            ]
        )
    return rows


def _image_rows(images: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    rows = []
    for image in images:
        user = next((i for i, v in instances.items() if v.get("ImageId") == image["ImageId"]), None)
        link = (
            _link(user, instances, "its source image")
            if user
            else _link(image.get("SourceInstanceId"), instances, "image of it")
        )
        rows.append(
            ["AMI", image["ImageId"], image.get("Name", "-"), image["State"], *_credit(image, link)]
        )
    return rows


def _template_rows(templates: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    # AWS tags each instance with the launch template it came from
    used_by = {
        extract_tags_dict(i.get("Tags")).get("aws:ec2launchtemplate:id"): iid
        for iid, i in instances.items()
    }
    rows = []
    for template in templates:
        template_id = template["LaunchTemplateId"]
        link = _link(used_by.get(template_id), instances, "launched it")
        rows.append(
            [
                "Launch template",
                template_id,
                template["LaunchTemplateName"],
                "-",
                *_credit(template, link),
            ]
        )
    return rows


def _group_ids(instance: Resource) -> set[str]:
    """Return the security groups on every network interface, not just the primary one."""
    groups = list(instance.get("SecurityGroups", []))
    for interface in instance.get("NetworkInterfaces", []):
        groups.extend(interface.get("Groups", []))
    return {group["GroupId"] for group in groups}


def _security_group_rows(groups: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    rows = []
    for group in groups:
        group_id, name = group["GroupId"], group["GroupName"]
        users = [
            _link(iid, instances, "")[0]
            for iid, i in instances.items()
            if group_id in _group_ids(i)
        ]
        marked = is_managed_by_remote(group) or name.startswith(MARKER_PREFIX)
        if not (marked or users):
            continue
        why = CREATED if marked else "attached"
        if not users:
            why += ", not on an instance"
        rows.append(["Security group", group_id, name, "-", ", ".join(users) or "-", why])
    return rows


def _address_rows(addresses: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    return [
        ["Elastic IP", a.get("AllocationId", "-"), a["PublicIp"], "-"]
        + list(_link(a.get("InstanceId"), instances, "attached"))
        for a in addresses
    ]


def _alarm_rows(alarms: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    rows = []
    for alarm in alarms:
        name = alarm["AlarmName"]
        dimensions = {d["Name"]: d["Value"] for d in alarm.get("Dimensions", [])}
        instance_id = dimensions.get("InstanceId")
        if name.startswith(MARKER_PREFIX):
            link = _marked(instance_id, instances)
        elif instance_id in instances:
            link = _link(instance_id, instances, "monitors it")
        else:
            continue
        rows.append(["Alarm", "-", name, alarm["StateValue"], *link])
    return rows


def _schedule_rows(schedules: list[Resource], instances: dict[str, Resource]) -> list[Row]:
    rows = []
    for schedule in schedules:
        parsed = parse_schedule_name(schedule["Name"])
        link = _marked(parsed["instance_id"] if parsed else None, instances)
        rows.append(["Schedule", "-", schedule["Name"], schedule.get("State", "-"), *link])
    return rows


@handle_cli_errors
def resources() -> None:
    """
    List AWS resources remote may have created, or that relate to an instance.

    Covers the current region only, and changes nothing. The Why column shows how each
    resource is linked:

    - "created by remote": carries a remotepy name or tag
    - "possible": you own it, but nothing records that remote created it
    - "instance gone": its instance no longer exists
    - anything else: how it relates to the instance shown

    The free remotepy-scheduler-role IAM role is not listed.

    Examples:
        remote resources
    """
    ec2 = get_ec2_client()
    # Everything else is classified against this list, so a failure here is fatal
    reservations = _fetch(
        ec2,
        "EC2",
        "describe_instances",
        "Reservations",
        Filters=[{"Name": "instance-state-name", "Values": EXTANT_STATES}],
    )
    instances = {i["InstanceId"]: i for r in reservations for i in r["Instances"]}

    unchecked: list[str] = []

    def attempt(label: str, fetch: Callable[[], list[Resource]]) -> list[Resource]:
        try:
            return fetch()
        except AWSServiceError as e:
            print_warning(f"Could not check {label}: {e}")
            unchecked.append(label)
            return []

    def addresses() -> list[Resource]:
        with handle_aws_errors("EC2", "describe_addresses"):
            return cast(list[Resource], ec2.describe_addresses()["Addresses"])

    def owned(operation: str, key: str) -> Callable[[], list[Resource]]:
        kwargs = {"describe_snapshots": "OwnerIds", "describe_images": "Owners"}
        scope = {kwargs[operation]: ["self"]} if operation in kwargs else {}
        return lambda: _fetch(ec2, "EC2", operation, key, **scope)

    volumes = attempt("volumes", owned("describe_volumes", "Volumes"))
    snapshots = attempt("snapshots", owned("describe_snapshots", "Snapshots"))
    images = attempt("AMIs", owned("describe_images", "Images"))
    templates = attempt("launch templates", owned("describe_launch_templates", "LaunchTemplates"))
    groups = attempt("security groups", owned("describe_security_groups", "SecurityGroups"))
    ips = attempt("Elastic IPs", addresses)
    alarms = attempt(
        "alarms",
        lambda: _fetch(get_cloudwatch_client(), "CloudWatch", "describe_alarms", "MetricAlarms"),
    )
    schedules = attempt("schedules", list_schedules)

    rows = [
        *_instance_rows(instances),
        *_volume_rows(volumes, instances),
        *_snapshot_rows(snapshots, volumes, instances),
        *_image_rows(images, instances),
        *_template_rows(templates, instances),
        *_security_group_rows(groups, instances),
        *_address_rows(ips, instances),
        *_alarm_rows(alarms, instances),
        *_schedule_rows(schedules, instances),
    ]

    region = ec2.meta.region_name
    if rows:
        columns = [
            styled_column("Type"),
            styled_column("ID", "id", no_wrap=True),
            styled_column("Name", "name"),
            styled_column("State"),
            styled_column("Instance", "name"),
            styled_column("Why"),
        ]
        cells = [[escape(cell) for cell in row] for row in rows]
        for row in cells:
            style = get_status_style(row[3])
            row[3] = f"[{style}]{row[3]}[/{style}]"
        table = create_table(f"Resources in {region}", columns, cells)
        # Alarms and schedules have no ID, so a shortened name would make them unidentifiable
        table.columns[2].overflow = "fold"
        console.print(table)
    elif not unchecked:
        print_info(f"No resources found in {region}")

    if unchecked:
        print_warning(f"Incomplete: could not check {', '.join(unchecked)} in {region}")
        raise typer.Exit(1)
