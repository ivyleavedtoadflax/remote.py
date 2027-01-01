"""Tests for the `remote resources` command."""

import pytest
from botocore.exceptions import ClientError
from typer.testing import CliRunner

from remote.__main__ import app

runner = CliRunner()

LIVE = "i-0aaaaaaaaaaaaaaaa"
GONE = "i-0bbbbbbbbbbbbbbbb"


def tags(**kwargs):
    return [{"Key": k, "Value": v} for k, v in kwargs.items()]


@pytest.fixture
def aws(mocker):
    """Fake AWS: maps each operation to its pages, or to an exception to raise."""
    pages = {
        "describe_instances": [{"Reservations": []}],
        "describe_volumes": [{"Volumes": []}],
        "describe_snapshots": [{"Snapshots": []}],
        "describe_images": [{"Images": []}],
        "describe_launch_templates": [{"LaunchTemplates": []}],
        "describe_security_groups": [{"SecurityGroups": []}],
        "describe_alarms": [{"MetricAlarms": []}],
    }
    calls = {}

    def get_paginator(operation):
        def paginate(**kwargs):
            calls[operation] = kwargs
            if isinstance(pages[operation], Exception):
                raise pages[operation]
            return pages[operation]

        return mocker.Mock(paginate=paginate)

    ec2 = mocker.patch("remote.resources.get_ec2_client").return_value
    ec2.meta.region_name = "eu-west-1"
    ec2.get_paginator.side_effect = get_paginator
    ec2.describe_addresses.return_value = {"Addresses": []}
    cloudwatch = mocker.patch("remote.resources.get_cloudwatch_client").return_value
    cloudwatch.get_paginator.side_effect = get_paginator
    schedules = mocker.patch("remote.resources.list_schedules", return_value=[])
    return mocker.Mock(pages=pages, calls=calls, ec2=ec2, schedules=schedules)


@pytest.fixture
def live_instance(aws):
    instance = {
        "InstanceId": LIVE,
        "ImageId": "ami-used",
        "State": {"Name": "stopped"},
        "SecurityGroups": [{"GroupId": "sg-attached"}],
        "Tags": [*tags(Name="web"), {"Key": "aws:ec2launchtemplate:id", "Value": "lt-used"}],
    }
    aws.pages["describe_instances"] = [{"Reservations": [{"Instances": [instance]}]}]
    return instance


def run(exit_code=0):
    """Run the command and return its output plus table rows keyed by ID (or name if no ID)."""
    result = runner.invoke(app, ["resources"])
    assert result.exit_code == exit_code, result.output
    rows = {}
    for line in result.stdout.splitlines():
        cells = [c.strip() for c in line.split("│")[1:-1]]
        if len(cells) == 6:
            rows[cells[1] if cells[1] != "-" else cells[2]] = cells[4:]
    return result.stdout, rows


@pytest.fixture(autouse=True)
def plain_console(mocker):
    """Print without colour codes so table cells can be compared exactly."""
    from rich.console import Console

    mocker.patch("remote.resources.console", Console(width=250))


def test_reports_region_when_nothing_found(aws):
    output, rows = run()

    assert "No resources found in eu-west-1" in output
    assert rows == {}


def test_asks_only_for_extant_instances_and_self_owned_resources(aws):
    run()

    states = aws.calls["describe_instances"]["Filters"][0]["Values"]
    assert set(states) == {"pending", "running", "stopping", "stopped"}
    assert aws.calls["describe_snapshots"] == {"OwnerIds": ["self"]}
    assert aws.calls["describe_images"] == {"Owners": ["self"]}


def test_links_resources_to_live_instance(aws, live_instance):
    aws.pages["describe_volumes"] = [
        {
            "Volumes": [
                {"VolumeId": "vol-1", "State": "in-use", "Attachments": [{"InstanceId": LIVE}]}
            ]
        }
    ]
    aws.pages["describe_snapshots"] = [
        {"Snapshots": [{"SnapshotId": "snap-1", "State": "completed", "VolumeId": "vol-1"}]}
    ]
    aws.pages["describe_images"] = [
        {
            "Images": [
                {"ImageId": "ami-used", "Name": "a", "State": "available"},
                {
                    "ImageId": "ami-made",
                    "Name": "b",
                    "State": "available",
                    "SourceInstanceId": LIVE,
                },
            ]
        }
    ]
    aws.pages["describe_launch_templates"] = [
        {"LaunchTemplates": [{"LaunchTemplateId": "lt-used", "LaunchTemplateName": "base"}]}
    ]
    aws.pages["describe_security_groups"] = [
        {"SecurityGroups": [{"GroupId": "sg-attached", "GroupName": "default"}]}
    ]
    aws.ec2.describe_addresses.return_value = {
        "Addresses": [
            {"AllocationId": "eipalloc-1", "PublicIp": "203.0.113.1", "InstanceId": LIVE},
            {"AllocationId": "eipalloc-2", "PublicIp": "203.0.113.2"},
        ]
    }
    aws.pages["describe_alarms"] = [
        {
            "MetricAlarms": [
                {
                    "AlarmName": "my-alarm",
                    "StateValue": "OK",
                    "Dimensions": [{"Name": "InstanceId", "Value": LIVE}],
                },
                {"AlarmName": "unrelated", "StateValue": "OK"},
            ]
        }
    ]
    aws.schedules.return_value = [{"Name": f"remotepy-wake-{LIVE}", "State": "ENABLED"}]

    _, rows = run()

    assert rows == {
        LIVE: ["web", "possible"],
        "vol-1": ["web", "attached"],
        "snap-1": ["web", "snapshot of its volume"],
        "ami-used": ["web", "its source image"],
        "ami-made": ["web", "image of it"],
        "lt-used": ["web", "launched it"],
        "sg-attached": ["web", "attached"],
        "eipalloc-1": ["web", "attached"],
        "eipalloc-2": ["-", "possible"],
        "my-alarm": ["web", "monitors it"],
        f"remotepy-wake-{LIVE}": ["web", "created by remote"],
    }


def test_lists_leftovers_without_a_live_instance(aws):
    """Leftovers must still show up: they are the ones that go unnoticed on a bill."""
    aws.pages["describe_volumes"] = [{"Volumes": [{"VolumeId": "vol-1", "State": "available"}]}]
    # Two pages, to prove later pages are read
    aws.pages["describe_snapshots"] = [
        {"Snapshots": [{"SnapshotId": "snap-1", "State": "completed", "VolumeId": "vol-deleted"}]},
        {
            "Snapshots": [
                {
                    "SnapshotId": "snap-2",
                    "State": "completed",
                    "Description": f"Created by CreateImage({GONE}) for ami-1",
                }
            ]
        },
    ]
    aws.pages["describe_images"] = [
        {"Images": [{"ImageId": "ami-1", "State": "available", "SourceInstanceId": GONE}]}
    ]
    aws.pages["describe_security_groups"] = [
        {
            "SecurityGroups": [
                {"GroupId": "sg-tagged", "GroupName": "x", "Tags": tags(ManagedBy="remotepy")},
                {"GroupId": "sg-named", "GroupName": "remotepy-web"},
                {"GroupId": "sg-other", "GroupName": "default"},
            ]
        }
    ]
    aws.pages["describe_alarms"] = [
        {
            "MetricAlarms": [
                {
                    "AlarmName": f"remotepy-autoterminate-{GONE}",
                    "StateValue": "INSUFFICIENT_DATA",
                    "Dimensions": [{"Name": "InstanceId", "Value": GONE}],
                }
            ]
        }
    ]
    aws.schedules.return_value = [
        {"Name": f"remotepy-sleep-{GONE}", "State": "ENABLED"},
        {"Name": "remotepy-odd", "State": "ENABLED"},
    ]

    _, rows = run()

    assert rows == {
        "vol-1": ["-", "possible"],
        "snap-1": ["-", "possible"],
        "snap-2": [GONE, "possible, instance gone"],
        "ami-1": [GONE, "possible, instance gone"],
        "sg-tagged": ["-", "created by remote, not on an instance"],
        "sg-named": ["-", "created by remote, not on an instance"],
        f"remotepy-autoterminate-{GONE}": [GONE, "created by remote, instance gone"],
        f"remotepy-sleep-{GONE}": [GONE, "created by remote, instance gone"],
        "remotepy-odd": ["-", "created by remote"],
    }


def test_volume_managed_by_an_aws_service_has_no_instance(aws):
    """AWS omits InstanceId for these, e.g. a volume on an ECS Fargate task."""
    aws.pages["describe_volumes"] = [
        {"Volumes": [{"VolumeId": "vol-1", "State": "in-use", "Attachments": [{}]}]}
    ]
    aws.pages["describe_snapshots"] = [
        {"Snapshots": [{"SnapshotId": "snap-1", "State": "completed", "VolumeId": "vol-1"}]}
    ]

    _, rows = run()

    assert rows == {"vol-1": ["-", "possible"], "snap-1": ["-", "possible"]}


def test_security_group_on_secondary_interface_counts_as_attached(aws, live_instance):
    live_instance["NetworkInterfaces"] = [{"Groups": [{"GroupId": "sg-second"}]}]
    aws.pages["describe_security_groups"] = [
        {"SecurityGroups": [{"GroupId": "sg-second", "GroupName": "remotepy-web"}]}
    ]

    _, rows = run()

    assert rows["sg-second"] == ["web", "created by remote"]


def test_marked_resources_are_credited_to_remote(aws, live_instance):
    marker = tags(ManagedBy="remotepy")
    live_instance["Tags"] = [*tags(Name="web"), *marker]
    aws.pages["describe_snapshots"] = [
        {"Snapshots": [{"SnapshotId": "snap-1", "State": "completed", "Tags": marker}]}
    ]
    image = {"State": "available", "Tags": marker}
    aws.pages["describe_images"] = [
        {
            "Images": [
                {**image, "ImageId": "ami-live", "SourceInstanceId": LIVE},
                {**image, "ImageId": "ami-gone", "SourceInstanceId": GONE},
            ]
        }
    ]
    template = {"LaunchTemplateId": "lt-1", "LaunchTemplateName": "base", "Tags": marker}
    aws.pages["describe_launch_templates"] = [{"LaunchTemplates": [template]}]

    _, rows = run()

    assert rows == {
        LIVE: ["web", "created by remote"],
        "snap-1": ["-", "created by remote"],
        "ami-live": ["web", "created by remote, image of it"],
        "ami-gone": [GONE, "created by remote, instance gone"],
        "lt-1": ["-", "created by remote"],
    }


def test_markup_in_names_is_printed_literally(aws, live_instance):
    live_instance["Tags"] = tags(Name="[/red]web")

    _, rows = run()

    assert rows[LIVE][0] == "[/red]web"


def test_long_names_are_not_cut_off_on_narrow_terminals(aws, mocker):
    from rich.console import Console

    mocker.patch("remote.resources.console", Console(width=80))
    name = f"remotepy-wake-weekday-mornings-{GONE}"
    aws.schedules.return_value = [{"Name": name, "State": "ENABLED"}]

    result = runner.invoke(app, ["resources"])

    lines = [line.split("│") for line in result.stdout.splitlines() if "│" in line]
    assert "".join(cells[3].strip() for cells in lines) == name


def denied(operation):
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, operation)


@pytest.mark.parametrize("has_instance", [True, False])
def test_denied_call_is_reported_not_shown_as_empty(aws, request, has_instance):
    if has_instance:
        request.getfixturevalue("live_instance")
    aws.pages["describe_alarms"] = denied("DescribeAlarms")
    aws.ec2.describe_addresses.side_effect = denied("DescribeAddresses")

    output, rows = run(exit_code=1)

    assert "Incomplete: could not check Elastic IPs, alarms in eu-west-1" in output
    assert "No resources found" not in output
    assert (LIVE in rows) is has_instance


def test_failure_to_list_instances_is_fatal(aws):
    aws.pages["describe_instances"] = denied("DescribeInstances")

    output, _ = run(exit_code=1)

    assert "AWS Error" in output
    assert "describe_volumes" not in aws.calls
