# FlowForge

FlowForge runs configurable, multi-step OpenCode workflows against task queues.
Browse projects, inspect recorded attempts, and follow live events in the
terminal, or run bounded batches from the command line. Each project keeps its
own queue and history. Navigation never starts an agent.

![FlowForge task workspace with a sample project's queue and task details](assets/ui/project-workspace.png)

## Install once, use from any directory

On Linux or macOS with Python 3.10+ and pipx installed:

```sh
pipx install git+https://github.com/zmzm/flow-forge.git
pipx ensurepath  # reopen the terminal if pipx updates your PATH
cd /path/to/your/project
flowforge add
flowforge         # opens Projects; it never starts a run by itself
```

`flowforge add` registers exactly the current folder (not its enclosing Git root).
Its name defaults to the folder name with unsupported characters replaced by a dash;
use `--name NAME` to choose another ID. Registration leaves your checkout untouched.
The default task inbox is `~/.local/state/flowforge/NAME/tasks/`; create a folder
with a `task.md` there and run `flowforge sync --project NAME` to discover it.
Or register an **existing** task directory with `flowforge add --tasks-dir ./tasks`
and then sync. Use `flowforge project show NAME` to see the actual paths.
`FLOWFORGE_CONFIG_DIR` and `FLOWFORGE_STATE_DIR` still override the user defaults.

Update the pipx install with `pipx upgrade flowforge-cli`. From a local checkout
you can instead use `pipx install .`. The source launcher `./flowforge`, explicit
`flowforge ui`, and the advanced `flowforge project add` syntax remain available.

### Import from Trello

In a registered workspace, connect a board by URL. Choose the intake list when
prompted, or pass its exact name or ID with `--list`. Add another board with a
different local name to keep both sources in the same project.

```sh
flowforge trello add https://trello.com/b/AbCd1234 --source alerts
flowforge trello sources
flowforge trello pull --source alerts --json                 # preview
flowforge trello pull --source alerts --apply --expected-plan DIGEST
```

Set `FLOWFORGE_TRELLO_API_KEY` and `FLOWFORGE_TRELLO_API_TOKEN` in your operator
environment. Adding a source never changes Trello or starts a task; applying a
pull only imports into the local project. [Trello setup and limitations](docs/trello.md).

## Try the terminal UI from a checkout

You need Python 3.10+ on a Unix-like system. Install the optional UI dependencies
from the repository root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-ui.txt
```

The example below registers and syncs a disposable project. It uses separate
config and state directories, so it leaves your existing registrations alone.
You can browse without OpenCode or a model account. Agent configuration
notices are expected until you set up a workflow for execution.

```sh
(
  set -eu
  . .venv/bin/activate
  demo="$(mktemp -d "${TMPDIR:-/tmp}/flowforge-demo.XXXXXX")"
  export FLOWFORGE_CONFIG_DIR="$demo/config"
  export FLOWFORGE_STATE_DIR="$demo/state"

  mkdir -p "$demo/workspace" "$demo/tasks/retry-policy"
  printf '%s\n' '# Review the webhook retry policy' > "$demo/tasks/retry-policy/task.md"

  ./flowforge project add demo --workspace "$demo/workspace" --tasks-dir "$demo/tasks"
  ./flowforge sync --project demo
  ./flowforge ui
)
```

Press **Enter** to open the project or view a task, **/** to filter, **Esc** to go
back, and **?** for help. In a project, **h** shows the selected task's recorded
attempts (**l** opens the selected attempt's saved log). From the task list,
**l** opens the live feed and **a** there opens the task's last saved log.
**i** shows local settings and integrations. Exit with **q**. The sample directory is left on disk; the project's
registration is only visible when using its isolated config directory.

<details>
<summary>Preview the Projects screen with zero, one, or several projects</summary>

**No projects registered**: open setup instructions without creating anything.

![Projects welcome screen with an Add first project setup action](assets/ui/projects-empty.png)

**One readable project**: open its task queue directly from a card.

![Single-project card showing the sample project's task count and readable queue](assets/ui/projects-single.png)

**Several projects**: filter the list and choose a queue.

![Projects picker listing several example projects and each queue's read status](assets/ui/projects-multiple.png)

</details>

## Use it with your own projects

Register an existing workspace with a directory of `task.md` files or an existing
JSONL queue. See the [project setup guide](docs/projects.md) for both options,
configuration paths, and [workflow and agent setup](docs/projects.md#workflows-and-agents).

To **run tasks**, install and authenticate OpenCode and supply the agents
referenced by your workflow. Check a registered project with
`./flowforge doctor --project NAME` before running it. Start explicitly with
`./flowforge run --project NAME --max-tasks 1` or press **r** in its task view.
FlowForge uses local execution locks; it is not an agent sandbox. Quitting the
UI during an active run stops the attempt and waits for cleanup.

- [Headless deployment, systemd scheduling, and Telegram alerts](docs/headless-server.md)
- [Existing JSONL queues and compatibility commands](docs/projects.md#existing-jsonl-queues-and-compatibility-commands)
- [Machine-readable commands](docs/hermes.md) · [Runner configuration](docs/runners.md)
- [Development setup and checks](docs/development.md)
