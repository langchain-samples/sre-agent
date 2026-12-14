"""CLI entry point for the autonomous SRE bot."""
import os
import sys
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.markdown import Markdown
from langgraph.types import Command
from response_text import response_text

load_dotenv()

console = Console()


def check_env():
    try:
        from llm import validate_provider_credentials
        validate_provider_credentials()
    except (RuntimeError, ValueError) as error:
        console.print(f"[red]{error}[/red]")
        console.print("Copy .env.example to .env and fill in your keys.")
        sys.exit(1)
    missing = []
    if not os.getenv("LANGSMITH_API_KEY"):
        missing.append("LANGSMITH_API_KEY")
    if missing:
        console.print(f"[red]Missing required env vars: {', '.join(missing)}[/red]")
        console.print("Copy .env.example to .env and fill in your keys.")
        sys.exit(1)


def pending_actions(result: dict) -> list[dict]:
    """Return the governance proposals behind a paused run."""
    import api

    return api._extract_action_requests(result.get("__interrupt__", []))


def show_proposal(actions: list[dict]) -> None:
    import api

    console.print()
    console.print(Panel(
        api._approval_description(actions),
        title="[yellow bold]⚠ APPROVAL REQUIRED[/yellow bold]",
        border_style="yellow",
    ))


def resume(agent, result: dict, config: dict, *, approve: bool, message: str = "") -> dict:
    """Resume a paused run with the terminal user's decision.

    The person at the terminal already holds the kubeconfig, so their approval
    counts as the single approval that dev and staging tiers require. Changes
    that need a quorum (production by default) go through Slack or the API.
    """
    from middleware import approval_policy as governance

    actions = pending_actions(result)
    if approve:
        required = [(a.get("plan") or {}).get("approvals") for a in actions]
        if not actions or any(n != 1 for n in required):
            console.print("[red]This change needs more than one approver. "
                          "Approve it through Slack or the authenticated API.[/red]")
            approve, message = False, "This change needs a quorum; it was not approved in the terminal."
    decision = {"type": "approve"} if approve else {"type": "reject", "message": message}
    with governance.execution_scope(None, actions if approve else []):
        return agent.invoke(
            Command(resume={"decisions": [decision] * max(len(actions), 1)}),
            config=config,
        )


def run_with_hitl(agent, messages: list[dict], config: dict) -> dict:
    """Invoke agent and handle any HITL interrupts in a loop."""
    result = agent.invoke({"messages": messages}, config=config)

    while result.get("__interrupt__"):
        show_proposal(pending_actions(result))
        console.print("[dim]Options: [bold]y[/bold]=approve  [bold]n[/bold]=reject  [bold]q[/bold]=quit. "
                      "To change the arguments, reject and ask again.[/dim]")
        choice = Prompt.ask("Your decision", choices=["y", "n", "q"], default="n")
        if choice == "q":
            console.print("[yellow]Cancelled.[/yellow]")
            return result
        feedback = "" if choice == "y" else Prompt.ask("Reason for rejection (optional)", default="")
        result = resume(agent, result, config, approve=choice == "y", message=feedback)

    return result


def print_response(result: dict):
    """Print the final agent response."""
    messages = result.get("messages", [])
    if not messages:
        return
    last = messages[-1]
    content = response_text(last)
    if content:
        console.print()
        console.print(Panel(Markdown(content), title="[green bold]SRE Bot[/green bold]", border_style="green"))


def print_todos(result: dict):
    """Print todo list if present."""
    todos = result.get("todos", [])
    if not todos:
        return
    console.print("\n[dim]Task progress:[/dim]")
    icons = {"completed": "✅", "in_progress": "🔄", "pending": "⏳"}
    for todo in todos:
        icon = icons.get(todo.get("status", "pending"), "•")
        console.print(f"  {icon} {todo.get('content', '')}")


def main():
    check_env()

    console.print(Panel(
        "[bold green]Autonomous SRE Bot[/bold green]\n"
        "[dim]Kubernetes cluster monitoring, diagnosis, and remediation[/dim]\n\n"
        "Commands:\n"
        "  [bold]audit[/bold] — full cluster health check\n"
        "  [bold]pods <namespace>[/bold] — inspect pod health\n"
        "  [bold]scaling <namespace>[/bold] — analyze scaling & HPA\n"
        "  [bold]performance <namespace>[/bold] — CPU/memory analysis\n"
        "  [bold]logs <namespace>[/bold] — scan logs for errors\n"
        "  [bold]fix <description>[/bold] — apply a specific change\n"
        "  [bold]quit[/bold] — exit",
        title="SRE Bot",
        border_style="blue",
    ))

    # Import here so env vars are loaded first
    from agent import create_sre_agent
    from config import make_agent_config

    agent = create_sre_agent()
    config = make_agent_config("sre-main")
    session_messages = []

    console.print(f"\n[dim]LangSmith project: {os.getenv('LANGSMITH_PROJECT', 'default')}[/dim]")
    console.print("[dim]Type your request or 'quit' to exit.[/dim]\n")

    while True:
        try:
            user_input = Prompt.ask("[bold blue]You[/bold blue]").strip()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Goodbye.[/dim]")
            break

        if not user_input:
            continue
        if user_input.lower() in ("quit", "exit", "q"):
            console.print("[dim]Goodbye.[/dim]")
            break

        # Expand shorthand commands
        if user_input.lower() == "audit":
            user_input = (
                "Run a full Kubernetes cluster health audit. Check all namespaces. "
                "Inspect pod health, scaling configuration, resource performance, and logs. "
                "Give me a prioritized list of issues and recommendations."
            )

        session_messages = [{"role": "user", "content": user_input}]

        with console.status("[bold green]Analyzing cluster...[/bold green]", spinner="dots"):
            pass  # Status shown during invoke below

        console.print(f"\n[dim]Running: {user_input[:80]}{'...' if len(user_input) > 80 else ''}[/dim]")

        try:
            result = run_with_hitl(agent, session_messages, config)
            print_todos(result)
            print_response(result)
        except Exception as e:
            console.print(f"\n[red]Error: {e}[/red]")
            import traceback
            console.print(f"[dim]{traceback.format_exc()}[/dim]")


if __name__ == "__main__":
    main()
