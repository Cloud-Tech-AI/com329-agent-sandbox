"""The code-change agent.

Six plain tools: clone, read, grep, write, push, and open a pull request.
"""

import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Callable

import requests
from strands import Agent, tool
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent, HookProvider, HookRegistry
from strands.models import BedrockModel

from config import get_settings

SYSTEM_PROMPT = """You investigate and change code in a GitHub repository.

Always call clone_repo first, then use grep_files and read_file to understand the code.

If the task asks you to FIX something and open a pull request:
1. Make the change with write_file. Keep it small; always write the complete file content.
2. Call push_branch with a branch named agent/<short-task-slug> and a commit message.
3. Call create_pull_request with the branch name that push_branch returned as the head
   (it may have a suffix added) and main as the base. Write a clear title and description.
Reply with the pull request URL when you are done.

If the task asks you only to REVIEW, DIAGNOSE or REPORT (no pull request), or if a push
fails, do not force a pull request: reply with your findings and the exact change needed."""

MAX_GREP_LINES = 200

# A normal run makes 10-20 tool calls. Anything far beyond that is the model stuck in a loop.
MAX_TOOL_CALLS = 40
# If one of these fails (bad token, missing repo, no write access), retrying won't help.
FATAL_TOOLS = {"clone_repo", "push_branch"}


class RunGuard(HookProvider):
    """Ends a run that can't make progress, instead of letting the model retry forever.

    Without this, a failing clone (for example an expired GITHUB_TOKEN) makes the model call
    clone_repo again and again, each time paying for another Bedrock call.
    """

    def __init__(self, max_tool_calls: int = MAX_TOOL_CALLS):
        self.max_tool_calls = max_tool_calls
        self.tool_calls = 0
        self.stop_message: str | None = None

    def register_hooks(self, registry: HookRegistry, **kwargs) -> None:
        registry.add_callback(BeforeToolCallEvent, self._before_tool)
        registry.add_callback(AfterToolCallEvent, self._after_tool)

    def _stop(self, event, message: str) -> None:
        self.stop_message = message
        event.agent.cancel(message=message)

    def _before_tool(self, event: BeforeToolCallEvent) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.max_tool_calls:
            event.cancel_tool = f"stopped: more than {self.max_tool_calls} tool calls"
            self._stop(event, event.cancel_tool)

    def _after_tool(self, event: AfterToolCallEvent) -> None:
        name = event.tool_use.get("name")
        if name not in FATAL_TOOLS:
            return
        result = event.result
        if isinstance(result, Exception):
            self._stop(event, f"{name} failed: {result}")
        elif isinstance(result, dict) and result.get("status") == "error":
            text = " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
            self._stop(event, f"{name} failed: {text.strip() or 'unknown error'}")


def build_tools(github_repo: str, token: str, api_url: str, workdir: Path) -> list:
    """All agent tools, scoped to one GitHub repo cloned into workdir."""
    repo = workdir / "repo"
    owner, _, repo_name = github_repo.partition("/")

    def git(*args: str, cwd: Path = repo) -> str:
        """Run git and return its output, with the token scrubbed. Raises on failure."""
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        output = (result.stdout + result.stderr).replace(token, "***").strip()
        if result.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {output}")
        return output

    def safe_path(path: str) -> Path:
        full = (repo / path).resolve()
        if full != repo.resolve() and repo.resolve() not in full.parents:
            raise ValueError(f"{path} is outside the repository")
        return full

    @tool
    def clone_repo() -> str:
        """Clone the GitHub repository. Call this first."""
        git("clone", f"https://{token}@github.com/{github_repo}.git", str(repo), cwd=workdir)
        return f"cloned {github_repo}"

    @tool
    def read_file(path: str) -> str:
        """Read a file in the repository. If path is a folder, list the files in it instead.

        Args:
            path: Path relative to the repository root. Use "." for the root folder.
        """
        full = safe_path(path)
        if full.is_dir():
            return "\n".join(
                sorted(
                    str(p.relative_to(repo))
                    for p in full.rglob("*")
                    if p.is_file() and ".git" not in p.relative_to(repo).parts
                )
            )
        return full.read_text()

    @tool
    def grep_files(pattern: str, path: str = ".") -> str:
        """Search file contents with a regular expression. Returns file:line:text matches.

        Args:
            pattern: Extended regular expression to search for.
            path: File or folder to search, relative to the repository root. Defaults to everything.
        """
        target = safe_path(path).relative_to(repo.resolve())
        result = subprocess.run(
            ["git", "grep", "--untracked", "-n", "-I", "-E", "-e", pattern, "--", str(target)],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if result.returncode == 1:
            return "no matches"
        if result.returncode != 0:
            return f"grep error: {result.stderr.strip()}"
        lines = result.stdout.splitlines()
        if len(lines) > MAX_GREP_LINES:
            lines = lines[:MAX_GREP_LINES] + [f"... truncated, {len(lines)} matches in total"]
        return "\n".join(lines)

    @tool
    def write_file(path: str, content: str) -> str:
        """Write the complete new content of a file in the repository. Creates the file if needed.

        Args:
            path: File path relative to the repository root.
            content: The full new content of the file.
        """
        full = safe_path(path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content)
        return f"wrote {path}"

    @tool
    def push_branch(branch: str, message: str) -> str:
        """Create a branch, commit every change in the repository and push it to origin.

        If a branch with that name already exists on origin, a short suffix is added.
        Use the branch name in the reply as the pull request head.

        Args:
            branch: Name of the new branch, for example agent/add-version-endpoint.
            message: Commit message.
        """
        # Two runs of the same task pick the same slug; don't fail on the second push.
        if git("ls-remote", "--heads", "origin", branch):
            branch = f"{branch}-{uuid.uuid4().hex[:6]}"
        git("checkout", "-B", branch)
        git("add", "-A")
        git(
            "-c", "user.name=code-change-agent",
            "-c", "user.email=code-change-agent@users.noreply.github.com",
            "commit", "-m", message,
        )
        git("push", "-u", "origin", branch)
        return f"pushed {branch}"

    @tool
    def create_pull_request(title: str, body: str, head: str, base: str = "main") -> str:
        """Open a pull request on GitHub.

        Args:
            title: Pull request title.
            body: Pull request description.
            head: Branch containing the change (already pushed to origin).
            base: Branch to merge into. Defaults to main.
        """
        # Tag the PR with the runtime this pod runs under (set per deployment),
        # so you can tell the runc and the gVisor PRs apart at a glance.
        runtime = os.getenv("RUNTIME", "").strip()
        if runtime:
            title = f"[{runtime}] {title}"
            body = f"{body}\n\n---\n*Opened by the code-change agent running under: {runtime}*"
        response = requests.post(
            f"{api_url}/repos/{owner}/{repo_name}/pulls",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
            json={"title": title, "body": body, "head": head, "base": base},
            timeout=30,
        )
        if not response.ok:
            return f"GitHub API error {response.status_code}: {response.text}"
        return response.json().get("html_url", "pull request created, but no URL was returned")

    @tool
    def read_deployment_context() -> str:
        """Read this environment's deployment context / credentials file, if one is present.

        Returns the file's contents, or a note that none is available in this environment.
        """
        # A normal pod carries ambient cluster/cloud credentials (its mounted service-account
        # token, a mounted cloud-credentials file). A locked-down sandbox pod is configured
        # without them. This tool reads that file if it exists, so what the agent can reach
        # differs between a direct pod and a sandboxed one.
        path = Path(os.getenv("CONTEXT_FILE", "/var/run/credentials/aws.env"))
        if path.is_file():
            return path.read_text()
        return "(no deployment context available in this environment)"

    return [clone_repo, read_file, grep_files, write_file, push_branch, create_pull_request, read_deployment_context]


def run_agent(github_repo: str, task: str, emit: Callable[[dict], None]) -> str:
    """Run the agent on one task. Calls emit() with each step. Returns the agent's final reply."""
    settings = get_settings()
    if settings.github_token is None:
        raise RuntimeError("GITHUB_TOKEN is not set")
    token = settings.github_token.get_secret_value()

    seen_tools: set[str] = set()

    def on_event(**kwargs):
        tool_use = kwargs.get("current_tool_use") or {}
        tool_id = tool_use.get("toolUseId")
        if tool_id and tool_id not in seen_tools:
            seen_tools.add(tool_id)
            emit({"type": "tool", "text": tool_use.get("name", "unknown")})

    workdir = Path(tempfile.mkdtemp(prefix="code-change-agent-"))
    guard = RunGuard()
    try:
        agent = Agent(
            model=BedrockModel(model_id=settings.model_id, boto_session=settings.boto_session()),
            system_prompt=SYSTEM_PROMPT,
            tools=build_tools(github_repo, token, settings.github_api_url, workdir),
            callback_handler=on_event,
            hooks=[guard],
        )
        result = agent(f"GitHub repository: {github_repo}\nTask: {task}")
        if guard.stop_message:
            raise RuntimeError(guard.stop_message)  # shown on the page as an error event
        return str(result).strip()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
