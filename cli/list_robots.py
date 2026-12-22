"""A utility to list the robots registered in the Destiny Repository."""

# ruff: noqa: T201
import destiny_sdk
import httpx2
from fastapi import status
from pydantic import TypeAdapter, ValidationError

from cli.client import ApiArgumentParser


def list_robots(client: httpx2.Client) -> list[destiny_sdk.robots.Robot]:
    """List all robots registered in destiny repository."""
    response = client.get("/robots/")

    if response.status_code >= status.HTTP_400_BAD_REQUEST:
        msg = response.json()["detail"]
        raise httpx2.HTTPError(msg)

    return TypeAdapter(list[destiny_sdk.robots.Robot]).validate_python(response.json())


if __name__ == "__main__":
    parser = ApiArgumentParser(
        description="List the robots registered in destiny repository"
    )
    parser.add_argument(
        "--json", action="store_true", help="Print the full robot records as JSON."
    )
    args = parser.parse_args()

    try:
        with args.client as client:
            robots = list_robots(client)
    except (httpx2.HTTPError, ValidationError) as exc:
        print(f"Listing robots failed: {exc}")
        raise SystemExit(1) from exc

    if args.json:
        print(
            TypeAdapter(list[destiny_sdk.robots.Robot])
            .dump_json(robots, indent=2)
            .decode()
        )
    else:
        for robot in sorted(robots, key=lambda r: r.name.lower()):
            print(f"{robot.id}  {robot.name}  ({robot.owner})")
