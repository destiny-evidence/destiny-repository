"""A utility to add or replace a robot automation in the Destiny Repository."""

# ruff: noqa: T201
import json
from pathlib import Path
from uuid import UUID

import destiny_sdk
import httpx2
from fastapi import status
from pydantic import ValidationError

from cli.client import ApiArgumentParser


def add_robot_automation(
    client: httpx2.Client,
    automation: destiny_sdk.robots.RobotAutomationIn,
    automation_id: UUID | None = None,
) -> destiny_sdk.robots.RobotAutomation:
    """Add a robot automation, or replace the one with the given ID."""
    body = automation.model_dump(mode="json")
    if automation_id:
        response = client.put(
            f"/enhancement-requests/automations/{automation_id}/", json=body
        )
    else:
        response = client.post("/enhancement-requests/automations/", json=body)

    if response.status_code >= status.HTTP_400_BAD_REQUEST:
        msg = response.json().get("detail", response.text)
        raise httpx2.HTTPError(msg)

    return destiny_sdk.robots.RobotAutomation.model_validate(response.json())


def argument_parser() -> ApiArgumentParser:
    """Create argument parser for adding a robot automation."""
    parser = ApiArgumentParser(
        description="Add or replace a robot automation in destiny repository"
    )

    parser.add_argument(
        "-a",
        "--automation-id",
        type=UUID,
        help="Replace the existing automation with this ID instead of adding one.",
    )

    parser.add_argument(
        "-r",
        "--robot-id",
        type=str,
        help="The ID of the robot to request enhancements from on a match.",
        required=True,
    )

    query = parser.add_mutually_exclusive_group(required=True)
    query.add_argument(
        "-q",
        "--query",
        type=str,
        help="The percolator query, as a JSON string.",
    )
    query.add_argument(
        "-f",
        "--query-file",
        type=Path,
        help="Path to a file containing the percolator query as JSON.",
    )

    return parser


if __name__ == "__main__":
    parser = argument_parser()
    args = parser.parse_args()

    try:
        raw_query = args.query if args.query else args.query_file.read_text()
        automation_to_add = destiny_sdk.robots.RobotAutomationIn(
            robot_id=args.robot_id,
            query=json.loads(raw_query),
        )

        with args.client as client:
            added_automation = add_robot_automation(
                client=client,
                automation=automation_to_add,
                automation_id=args.automation_id,
            )

        print(
            "Robot Automation Replaced"
            if args.automation_id
            else "New Robot Automation Added"
        )
        print(f"Environment: {args.env}")
        print(f"Automation Id: {added_automation.id}")
        print(f"Robot Id: {added_automation.robot_id}")
        print(f"Query: {json.dumps(added_automation.query)}")

    except (httpx2.HTTPError, ValidationError, json.JSONDecodeError, OSError) as exc:
        print(f"Adding robot automation failed: {exc}")
