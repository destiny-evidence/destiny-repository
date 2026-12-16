"""A utility to list the robot automations in the Destiny Repository."""

# ruff: noqa: T201
import json
from uuid import UUID

import destiny_sdk
import httpx2
from fastapi import status
from pydantic import TypeAdapter, ValidationError

from cli.client import ApiArgumentParser

_automations_adapter = TypeAdapter(list[destiny_sdk.robots.RobotAutomation])


def list_robot_automations(
    client: httpx2.Client,
) -> list[destiny_sdk.robots.RobotAutomation]:
    """List all robot automations in destiny repository."""
    response = client.get("/enhancement-requests/automations/")

    if response.status_code >= status.HTTP_400_BAD_REQUEST:
        msg = response.json().get("detail", response.text)
        raise httpx2.HTTPError(msg)

    return _automations_adapter.validate_python(response.json())


if __name__ == "__main__":
    parser = ApiArgumentParser(
        description="List the robot automations in destiny repository"
    )
    parser.add_argument(
        "-r", "--robot-id", type=UUID, help="Only list automations for this robot."
    )
    parser.add_argument(
        "--json", action="store_true", help="Print the full records as JSON."
    )
    args = parser.parse_args()

    try:
        with args.client as client:
            automations = list_robot_automations(client)
    except (httpx2.HTTPError, ValidationError) as exc:
        print(f"Listing robot automations failed: {exc}")
        raise SystemExit(1) from exc

    if args.robot_id:
        automations = [a for a in automations if a.robot_id == args.robot_id]

    if args.json:
        print(_automations_adapter.dump_json(automations, indent=2).decode())
    else:
        for automation in sorted(automations, key=lambda a: str(a.robot_id)):
            print(
                f"{automation.id}  robot={automation.robot_id}  "
                f"{json.dumps(automation.query)}"
            )
