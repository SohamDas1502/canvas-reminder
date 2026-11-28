"""Fill in course names the server couldn't look up, from your own computer.

    make course-names

Some universities show automated requests from cloud servers (like AWS) a bot check
instead of the subject page, so the website can only show the code. Their handbooks
answer normal requests from a home connection, so this runs the same honest lookup
(same "canvas-reminder-pipeline" identity, one request at a time) from your machine and
saves the names for every student at that university. Run it now and then, e.g. after
`make uni-report` shows "code only" courses.
"""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Attr

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from canvas_reminder.courses import HANDBOOKS, LookupUnavailable, handbook_name  # noqa: E402
from canvas_reminder.http_client import make_session  # noqa: E402

STACK = "canvas-reminder-web"
REGION = "ap-southeast-2"


def main() -> None:
    resources = boto3.client("cloudformation", region_name=REGION).describe_stack_resources(
        StackName=STACK, LogicalResourceId="CourseNamesTable"
    )["StackResources"]
    table = boto3.resource("dynamodb", region_name=REGION).Table(resources[0]["PhysicalResourceId"])
    missing = table.scan(FilterExpression=Attr("name").eq(""))["Items"]
    session = make_session()
    now = datetime.now(UTC)
    filled = 0
    for item in missing:
        domain, _, code = str(item["pk"]).rpartition("#")
        if domain not in HANDBOOKS:
            print(f"  {code:12} {domain}: no reader yet (see courses.HANDBOOKS)")
            continue
        try:
            name = handbook_name(session, domain, code, now.year)
        except LookupUnavailable as exc:
            print(f"  {code:12} {domain}: still unavailable ({exc})")
            continue
        if name:
            table.update_item(
                Key={"pk": item["pk"]},
                UpdateExpression="SET #n = :n, #s = :s, looked_up = :t, #ttl = :ttl",
                ExpressionAttributeNames={"#n": "name", "#s": "source", "#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":n": name,
                    ":s": "handbook-operator",
                    ":t": now.isoformat(),
                    ":ttl": int(now.timestamp()) + 365 * 86400,
                },
            )
            filled += 1
            print(f"  {code:12} {domain}: {name}")
        time.sleep(1)  # be polite: one request a second
    print(f"Filled {filled} of {len(missing)} missing names.")


if __name__ == "__main__":
    main()
