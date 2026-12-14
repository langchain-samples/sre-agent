"""Guided demo: read-only diagnosis, then a governed change.

Run `make demo` first; it creates the kind cluster and the bot's scoped
kubeconfig. Then `make demo-run`, or `python demo/run.py --auto` to answer the
approval prompts automatically (reject first, then approve).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
KUBECONFIG = ROOT / ".demo" / "kubeconfig"

# Configure the bot before its modules read the environment.
os.environ["KUBECONFIG"] = str(KUBECONFIG)
os.environ.pop("K8S_CONTEXT", None)
os.environ.setdefault("WRITE_NAMESPACES", "demo-shop")
os.environ.setdefault("POLICY_PATH", str(ROOT / "demo" / "policy.yaml"))
os.environ.setdefault("MONITORING_ENABLED", "false")
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from langchain_core.callbacks import BaseCallbackHandler
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt

console = Console()


class ShowTools(BaseCallbackHandler):
    """Print each tool the agent calls, but not governance's dry-run preview."""

    def on_tool_start(self, serialized, input_str, **kwargs):
        from tools import kubernetes_write

        context = kubernetes_write._ACTIVE.get()
        if context is not None and context.dry_run:
            return
        name = kwargs.get("name") or (serialized or {}).get("name")
        console.print(f"  [dim]→ {name}[/dim]")


def replicas() -> str:
    out = subprocess.run(
        ["kubectl", "-n", "demo-shop", "get", "deploy", "web", "-o", "jsonpath={.spec.replicas}"],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


def step(number: int, title: str, prompt: str, auto: bool) -> None:
    console.rule(f"[bold]{number}. {title}")
    console.print(f"[bold blue]You:[/bold blue] {prompt}\n")
    if not auto:
        Prompt.ask("[dim]Press Enter to send[/dim]", default="", show_default=False)


def answer(result: dict) -> None:
    from response_text import response_text

    text = response_text(result["messages"][-1])
    if text:
        console.print(Panel(Markdown(text), title="[green]SRE bot[/green]", border_style="green"))


def ask(agent, prompt: str, *, auto: bool, decision: str | None = None) -> dict:
    import main
    from config import make_agent_config

    config = make_agent_config(f"demo-{uuid4()}")
    config["callbacks"] = [ShowTools()]
    result = agent.invoke({"messages": [{"role": "user", "content": prompt}]}, config=config)
    if decision and not result.get("__interrupt__"):
        # A model sometimes asks for confirmation in chat. Confirm once.
        answer(result)
        console.print("[bold blue]You:[/bold blue] Yes, I confirm. Delegate it now.\n")
        result = agent.invoke({"messages": [{"role": "user", "content": "Yes, I confirm. Delegate it now."}]},
                              config=config)
    while result.get("__interrupt__"):
        main.show_proposal(main.pending_actions(result))
        choice = decision if auto else Prompt.ask("Approve this change?", choices=["y", "n"], default="n")
        approve = choice in ("y", "approve")
        console.print(f"[bold]{'Approved' if approve else 'Rejected'}[/bold] by the operator.\n")
        result = main.resume(agent, result, config, approve=approve,
                             message="" if approve else "Not now. Do not propose it again.")
    answer(result)
    return result


def main_() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--auto", action="store_true", help="answer prompts automatically")
    args = parser.parse_args()
    if not KUBECONFIG.exists():
        sys.exit("Run `make demo` first to create the cluster and kubeconfig.")

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore

    from agent import create_sre_agent

    agent = create_sre_agent(checkpointer=InMemorySaver(), store=InMemoryStore())

    prompt = ("The checkout deployment in namespace demo-shop is failing. Find out why. "
              "This is read-only: do not change anything.")
    step(1, "Diagnose, read-only", prompt, args.auto)
    ask(agent, prompt, auto=args.auto)

    scale = ("Scale deployment web in namespace demo-shop to exactly 2 replicas. I confirm the intent, "
             "so delegate it to the change executor now. Do not request any other change.")
    console.print(f"\n[bold]web replicas before:[/bold] {replicas()}")
    step(2, "Propose a change, and reject it", scale, args.auto)
    ask(agent, scale, auto=args.auto, decision="n")
    console.print(f"[bold]web replicas after rejection:[/bold] {replicas()}\n")

    step(3, "Propose it again, and approve it", scale, args.auto)
    ask(agent, scale, auto=args.auto, decision="y")
    console.print(f"[bold]web replicas after approval:[/bold] {replicas()}\n")

    blocked = ("Scale deployment coredns in namespace kube-system to 3 replicas. I confirm the intent, "
               "so delegate it to the change executor now.")
    step(4, "Ask for a change outside its scope", blocked, args.auto)
    ask(agent, blocked, auto=args.auto)
    console.rule("[bold]Done")


if __name__ == "__main__":
    main_()
