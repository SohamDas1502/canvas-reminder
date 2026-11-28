"""Which universities your students are at, and which need a course-name reader.

    make uni-report

Reads the web stack's tables (your AWS credentials). Shows active students per university
and how many of that university's course codes have a name vs. fall back to the code.
A university with many students and many "code only" courses is worth adding to
canvas_reminder.courses.HANDBOOKS. Prints counts only, never student details.
"""

from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from canvas_reminder.courses import HANDBOOKS  # noqa: E402

STACK = "canvas-reminder-web"
REGION = "ap-southeast-2"


def scan(table: Any) -> list[dict[str, Any]]:
    items, kwargs = [], {}
    while True:
        page = table.scan(**kwargs)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def main() -> None:
    resources = boto3.client("cloudformation", region_name=REGION).describe_stack_resources(
        StackName=STACK
    )["StackResources"]
    tables = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in resources
        if r["ResourceType"] == "AWS::DynamoDB::Table"
    }
    dynamodb = boto3.resource("dynamodb", region_name=REGION)

    students: Counter[str] = Counter()
    for user in scan(dynamodb.Table(tables["UsersTable"])):
        if user.get("status") == "active" and user.get("feed_set"):
            students[str(user.get("university", "not checked yet"))] += 1

    named: dict[str, Counter[str]] = defaultdict(Counter)
    for item in scan(dynamodb.Table(tables["CourseNamesTable"])):
        pk = str(item["pk"])
        if pk.startswith("search-budget#"):
            print(f"Searches used {pk.split('#', 1)[1]}: {item.get('count', 0)}")
            continue
        domain = pk.rsplit("#", 1)[0]
        named[domain]["named" if item.get("name") else "code only"] += 1

    print(f"\n{'University':32} {'Students':>8} {'Named':>6} {'Code only':>9}  Reader")
    for university in sorted(set(students) | set(named), key=lambda u: -students[u]):
        counts = named.get(university, Counter())
        reader = "yes" if university in HANDBOOKS else "no  <- consider adding"
        print(
            f"{university:32} {students[university]:>8} {counts['named']:>6} "
            f"{counts['code only']:>9}  {reader}"
        )


if __name__ == "__main__":
    main()
