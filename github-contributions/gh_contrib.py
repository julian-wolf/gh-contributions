#!/usr/bin/env python3
"""
GitHub Contributions CLI - View user contribution statistics per repository for an organization.
"""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(
    name="gh-contrib",
    help="View GitHub user contribution statistics per repository for an organization.",
)
console = Console()


# -----------------------------------------------------------------------------
# Auth helpers
# -----------------------------------------------------------------------------


def check_gh_installed() -> None:
    """Verify that the gh CLI is installed and accessible."""
    try:
        subprocess.run(
            ["gh", "--version"],
            capture_output=True,
            check=True,
        )
    except FileNotFoundError:
        console.print(
            "[red]Error:[/red] The GitHub CLI (gh) is not installed or not in PATH.\n"
            "Install it from https://cli.github.com/ and run [bold]gh auth login[/bold]."
        )
        raise typer.Exit(1)
    except subprocess.CalledProcessError:
        console.print("[red]Error:[/red] Failed to run gh CLI.")
        raise typer.Exit(1)


def check_auth_scopes() -> None:
    """
    Verify gh is authenticated and has the required scopes for private org access.
    Requires 'read:user' scope to see contributions in private/internal repos.
    """
    result = subprocess.run(
        ["gh", "auth", "status"],
        capture_output=True,
        text=True,
    )

    # gh auth status returns non-zero if not logged in
    if result.returncode != 0:
        console.print(
            "[red]Error:[/red] Not authenticated with GitHub CLI.\n"
            "Run [bold]gh auth login[/bold] to authenticate."
        )
        raise typer.Exit(1)

    # Check for read:user scope in the output
    output = result.stdout + result.stderr  # gh writes to stderr
    if "read:user" not in output:
        console.print(
            "[yellow]Warning:[/yellow] The 'read:user' scope may not be enabled.\n"
            "Private repository contributions will not be visible.\n"
            "To fix, run: [bold]gh auth refresh -s read:user[/bold]"
        )


# -----------------------------------------------------------------------------
# GraphQL helpers
# -----------------------------------------------------------------------------


class GraphQLError(Exception):
    """Raised when a GraphQL query fails."""

    pass


def graphql_query(query: str, variables: Optional[dict] = None) -> dict:
    """
    Execute a GraphQL query using gh api graphql.

    Args:
        query: The GraphQL query string.
        variables: Optional dict of query variables.

    Returns:
        The parsed JSON response data.

    Raises:
        GraphQLError: If the query fails or returns errors.
    """
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]

    if variables:
        for key, value in variables.items():
            cmd.extend(["-F", f"{key}={value}"])

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        error_msg = result.stderr.strip() or result.stdout.strip()
        raise GraphQLError(f"GraphQL query failed: {error_msg}")

    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise GraphQLError(f"Failed to parse GraphQL response: {e}")

    if "errors" in response:
        error_messages = [err.get("message", str(err)) for err in response["errors"]]
        raise GraphQLError(f"GraphQL errors: {'; '.join(error_messages)}")

    return response.get("data", {})


# -----------------------------------------------------------------------------
# GitHub API functions
# -----------------------------------------------------------------------------


def get_organization_id(org_login: str) -> str:
    """
    Resolve an organization login name to its GraphQL node ID.

    Args:
        org_login: The organization's login name (e.g., 'github').

    Returns:
        The organization's node ID.

    Raises:
        GraphQLError: If the organization is not found or inaccessible.
    """
    query = """
    query($org: String!) {
        organization(login: $org) {
            id
            name
        }
    }
    """
    data = graphql_query(query, {"org": org_login})

    if not data.get("organization"):
        raise GraphQLError(
            f"Organization '{org_login}' not found or you don't have access to it."
        )

    return data["organization"]["id"]


def get_contributions(
    username: str,
    org_id: str,
    from_date: datetime,
    to_date: datetime,
) -> dict:
    """
    Fetch contribution statistics for a user within an organization.

    Args:
        username: GitHub username to query.
        org_id: GraphQL node ID of the organization.
        from_date: Start of the date range.
        to_date: End of the date range.

    Returns:
        Dict with per-repository contribution counts.
    """
    query = """
    query($username: String!, $orgId: ID!, $from: DateTime!, $to: DateTime!) {
        user(login: $username) {
            login
            contributionsCollection(organizationID: $orgId, from: $from, to: $to) {
                totalCommitContributions
                totalIssueContributions
                totalPullRequestContributions
                totalPullRequestReviewContributions

                commitContributionsByRepository(maxRepositories: 100) {
                    repository {
                        name
                        nameWithOwner
                    }
                    contributions {
                        totalCount
                    }
                }

                issueContributionsByRepository(maxRepositories: 100) {
                    repository {
                        name
                        nameWithOwner
                    }
                    contributions {
                        totalCount
                    }
                }

                pullRequestContributionsByRepository(maxRepositories: 100) {
                    repository {
                        name
                        nameWithOwner
                    }
                    contributions {
                        totalCount
                    }
                }

                pullRequestReviewContributionsByRepository(maxRepositories: 100) {
                    repository {
                        name
                        nameWithOwner
                    }
                    contributions {
                        totalCount
                    }
                }
            }
        }
    }
    """

    variables = {
        "username": username,
        "orgId": org_id,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
    }

    data = graphql_query(query, variables)

    if not data.get("user"):
        raise GraphQLError(f"User '{username}' not found.")

    return data["user"]["contributionsCollection"]


def aggregate_contributions(contributions: dict) -> dict[str, dict]:
    """
    Aggregate contributions by repository from the GraphQL response.

    Args:
        contributions: The contributionsCollection from the GraphQL response.

    Returns:
        Dict mapping repo nameWithOwner to contribution counts.
    """
    repos: dict[str, dict] = {}

    # Process each contribution type
    type_mappings = [
        ("commitContributionsByRepository", "commits"),
        ("issueContributionsByRepository", "issues"),
        ("pullRequestContributionsByRepository", "prs"),
        ("pullRequestReviewContributionsByRepository", "reviews"),
    ]

    for field_name, key in type_mappings:
        for entry in contributions.get(field_name, []):
            repo_name = entry["repository"]["nameWithOwner"]
            count = entry["contributions"]["totalCount"]

            if repo_name not in repos:
                repos[repo_name] = {"commits": 0, "issues": 0, "prs": 0, "reviews": 0}

            repos[repo_name][key] = count

    return repos


# -----------------------------------------------------------------------------
# CLI commands
# -----------------------------------------------------------------------------


@app.command()
def stats(
    user: str = typer.Option(..., "--user", "-u", help="GitHub username to query."),
    org: str = typer.Option(
        ..., "--org", "-o", help="Organization login name to filter contributions."
    ),
    from_date: Optional[datetime] = typer.Option(
        None,
        "--from",
        "-f",
        help="Start date (YYYY-MM-DD). Defaults to 1 year ago.",
        formats=["%Y-%m-%d"],
    ),
    to_date: Optional[datetime] = typer.Option(
        None,
        "--to",
        "-t",
        help="End date (YYYY-MM-DD). Defaults to today.",
        formats=["%Y-%m-%d"],
    ),
) -> None:
    """
    Display contribution statistics for a user within an organization.

    Shows commits, issues, pull requests, and code reviews per repository.
    """
    # Set default date range (last 365 days, GitHub's max window)
    if to_date is None:
        to_date = datetime.now()
    if from_date is None:
        from_date = to_date - timedelta(days=365)

    # Validate date range
    if from_date > to_date:
        console.print("[red]Error:[/red] --from date must be before --to date.")
        raise typer.Exit(1)

    if (to_date - from_date).days > 365:
        console.print(
            "[yellow]Warning:[/yellow] GitHub limits contribution queries to 1 year. "
            "Results may be truncated."
        )

    # Check prerequisites
    check_gh_installed()
    check_auth_scopes()

    # Resolve organization ID
    with console.status(f"Looking up organization [bold]{org}[/bold]..."):
        try:
            org_id = get_organization_id(org)
        except GraphQLError as e:
            console.print(f"[red]Error:[/red] {e}")
            raise typer.Exit(1)

    # Fetch contributions
    with console.status(
        f"Fetching contributions for [bold]{user}[/bold] in [bold]{org}[/bold]..."
    ):
        try:
            contributions = get_contributions(user, org_id, from_date, to_date)
        except GraphQLError as e:
            console.print(f"[red]Error:[/red] {e}")
            raise typer.Exit(1)

    # Aggregate by repository
    repos = aggregate_contributions(contributions)

    if not repos:
        console.print(
            f"\nNo contributions found for [bold]{user}[/bold] in [bold]{org}[/bold] "
            f"between {from_date.date()} and {to_date.date()}."
        )
        raise typer.Exit(0)

    # Display results
    table = Table(
        title=f"Contributions by {user} in {org}\n({from_date.date()} to {to_date.date()})"
    )
    table.add_column("Repository", style="cyan", no_wrap=True)
    table.add_column("Commits", justify="right", style="green")
    table.add_column("Issues", justify="right", style="yellow")
    table.add_column("PRs", justify="right", style="magenta")
    table.add_column("Reviews", justify="right", style="blue")
    table.add_column("Total", justify="right", style="bold white")

    # Sort by total contributions descending
    sorted_repos = sorted(
        repos.items(),
        key=lambda x: sum(x[1].values()),
        reverse=True,
    )

    totals = {"commits": 0, "issues": 0, "prs": 0, "reviews": 0}

    for repo_name, counts in sorted_repos:
        row_total = sum(counts.values())
        table.add_row(
            repo_name,
            str(counts["commits"]),
            str(counts["issues"]),
            str(counts["prs"]),
            str(counts["reviews"]),
            str(row_total),
        )
        for key in totals:
            totals[key] += counts[key]

    # Add totals row
    grand_total = sum(totals.values())
    table.add_section()
    table.add_row(
        "[bold]Total[/bold]",
        f"[bold]{totals['commits']}[/bold]",
        f"[bold]{totals['issues']}[/bold]",
        f"[bold]{totals['prs']}[/bold]",
        f"[bold]{totals['reviews']}[/bold]",
        f"[bold]{grand_total}[/bold]",
    )

    console.print()
    console.print(table)


# -----------------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------------

if __name__ == "__main__":
    app()
