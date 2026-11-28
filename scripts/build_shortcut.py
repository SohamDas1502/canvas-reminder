"""Build the one-tap "Duely" Apple Shortcut and sign it (macOS only).

    make shortcut

What the shortcut does on the phone:
  1. Asks for the user's token once, when it is added.
  2. Fetches the reminders the phone doesn't have yet (`/api/apple/feed?pending=1`).
  3. For each: adds a reminder (title, alert time, notes) and confirms it back
     (`POST ack_url`), so it is never added twice.
  4. Shows a notification saying what it added (and, the first time, how to make it run
     daily). Nothing is shown when there's nothing new.

It only adds reminders; it never searches, edits or deletes them, which keeps it small and
avoids the confirmation prompts those actions show. Output: web/site/Duely.shortcut
"""

from __future__ import annotations

import plistlib
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "web" / "site" / "Duely.shortcut"
DEFAULT_SITE = "https://dmr2xpt5yy2rr.cloudfront.net"
OBJ = "￼"  # where a variable sits inside a text field


def output(name: str, action_uuid: str) -> dict[str, Any]:
    return {"OutputName": name, "OutputUUID": action_uuid, "Type": "ActionOutput"}


REPEAT_ITEM = {"Type": "Variable", "VariableName": "Repeat Item"}


def text(*parts: str | dict[str, Any]) -> dict[str, Any]:
    """A text field mixing plain strings and variables."""
    string, attachments = "", {}
    for part in parts:
        if isinstance(part, str):
            string += part
        else:
            attachments[f"{{{len(string)}, 1}}"] = part
            string += OBJ
    return {
        "Value": {"string": string, "attachmentsByRange": attachments},
        "WFSerializationType": "WFTextTokenString",
    }


def variable(ref: dict[str, Any]) -> dict[str, Any]:
    return {"Value": ref, "WFSerializationType": "WFTextTokenAttachment"}


def headers(token_uuid: str) -> dict[str, Any]:
    return {
        "Value": {
            "WFDictionaryFieldValueItems": [
                {
                    "WFItemType": 0,
                    "WFKey": text("Authorization"),
                    "WFValue": text("Bearer ", output("Text", token_uuid)),
                }
            ]
        },
        "WFSerializationType": "WFDictionaryFieldValue",
    }


def action(identifier: str, **parameters: Any) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": f"is.workflow.actions.{identifier}",
        "WFWorkflowActionParameters": parameters,
    }


def build(site: str) -> dict[str, Any]:
    ids = {
        name: str(uuid.uuid4()).upper()
        for name in (
            "token",
            "feed",
            "items",
            "title",
            "alert",
            "date",
            "notes",
            "ack",
            "repeat",
            "summary",
            "if",
        )
    }

    def value_of(key: str, name: str) -> dict[str, Any]:
        return action(
            "getvalueforkey",
            UUID=ids[name],
            WFGetDictionaryValueType="Value",
            WFDictionaryKey=key,
            WFInput=variable(REPEAT_ITEM),
        )

    actions = [
        # 0: the user's token, asked once on install (see WFWorkflowImportQuestions)
        action("gettext", UUID=ids["token"], WFTextActionText=""),
        # 1: reminders this phone doesn't have yet
        action(
            "downloadurl",
            UUID=ids["feed"],
            WFURL=f"{site}/api/apple/feed?pending=1",
            WFHTTPMethod="GET",
            ShowHeaders=True,
            WFHTTPHeaders=headers(ids["token"]),
        ),
        action(
            "getvalueforkey",
            UUID=ids["items"],
            WFGetDictionaryValueType="Value",
            WFDictionaryKey="items",
            WFInput=variable(output("Contents of URL", ids["feed"])),
        ),
        action(
            "repeat.each",
            UUID=ids["repeat"],
            GroupingIdentifier=ids["repeat"],
            WFControlFlowMode=0,
            WFInput=variable(output("Dictionary Value", ids["items"])),
        ),
        value_of("title", "title"),
        value_of("alert", "alert"),
        action(
            "detect.date",
            UUID=ids["date"],
            WFInput=variable(output("Dictionary Value", ids["alert"])),
        ),
        value_of("notes", "notes"),
        action(
            "addnewreminder",
            WFCalendarItemTitle=text(output("Dictionary Value", ids["title"])),
            WFAlertEnabled="Alert",
            WFAlertCondition="At Time",
            WFAlertCustomTime=text(output("Dates", ids["date"])),
            WFCalendarItemNotes=text(output("Dictionary Value", ids["notes"])),
        ),
        # confirm it, so the website never sends this one again
        value_of("ack_url", "ack"),
        action(
            "downloadurl",
            WFURL=text(output("Dictionary Value", ids["ack"])),
            WFHTTPMethod="POST",
            ShowHeaders=True,
            WFHTTPHeaders=headers(ids["token"]),
            WFHTTPBodyType="JSON",
        ),
        action("repeat.each", GroupingIdentifier=ids["repeat"], WFControlFlowMode=2),
        # tell the user what happened (the website leaves "summary" empty when nothing's new)
        action(
            "getvalueforkey",
            UUID=ids["summary"],
            WFGetDictionaryValueType="Value",
            WFDictionaryKey="summary",
            WFInput=variable(output("Contents of URL", ids["feed"])),
        ),
        action(
            "conditional",
            GroupingIdentifier=ids["if"],
            WFControlFlowMode=0,
            WFCondition=100,  # "has any value"
            WFInput={
                "Type": "Variable",
                "Variable": variable(output("Dictionary Value", ids["summary"])),
            },
        ),
        action(
            "notification",
            WFNotificationActionTitle="Duely",
            WFNotificationActionBody=text(output("Dictionary Value", ids["summary"])),
        ),
        action("conditional", GroupingIdentifier=ids["if"], WFControlFlowMode=2),
    ]
    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2302.0.4",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {
            "WFWorkflowIconStartColor": 4292093695,
            "WFWorkflowIconGlyphNumber": 59511,
        },
        "WFWorkflowImportQuestions": [
            {
                "ActionIndex": 0,
                "Category": "Parameter",
                "DefaultValue": "",
                "ParameterKey": "WFTextActionText",
                "Text": "Paste your code from the Duely website "
                "(Where you're reminded → Apple Reminders → Create my Shortcut token).",
            }
        ],
        "WFWorkflowInputContentItemClasses": [],
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": [],
        "WFWorkflowHasShortcutInputVariables": False,
        "WFQuickActionSurfaces": [],
    }


def main() -> None:
    site = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else DEFAULT_SITE
    with tempfile.TemporaryDirectory() as tmp:
        unsigned = Path(tmp) / "Duely.shortcut"
        unsigned.write_bytes(plistlib.dumps(build(site), fmt=plistlib.FMT_BINARY))
        subprocess.run(
            [
                "shortcuts",
                "sign",
                "--mode",
                "anyone",
                "--input",
                str(unsigned),
                "--output",
                str(OUTPUT),
            ],
            check=True,
        )
    print(f"Signed shortcut written to {OUTPUT.relative_to(ROOT)} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
