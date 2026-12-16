---
sidebar_position: 7
---

# Rex Backend

:::caution[Experimental]
The `rex` backend is opt-in. The default backend is tmux. Report problems at [github.com/awslabs/cli-agent-orchestrator/issues](https://github.com/awslabs/cli-agent-orchestrator/issues).
:::

With the `rex` backend, CAO runs its terminals on a [Rex](https://www.superlogical.com/rex/docs/what-is-rex) server, and the Rex app shows them: one Rex session per CAO session and one window (an app tab) per CAO terminal. CAO runs a Rex server of its own, apart from the one the app starts for your own terminals, and you add it to the Rex app as a host. CAO only touches blocks it labeled for itself. Programs that report Rex program status (OSC 7501), such as Claude Code, drive inbox delivery from the server's event stream. The full reference is [docs/rex.md](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/rex.md) in the repository.

## Prerequisites

- Rex 1.0.1 or later on the machine where CAO runs. CAO runs `rex` from `terminal.rex_binary`, else from `PATH`, else, on macOS, the copy inside `/Applications/Rex.app`.
- CAO was tested against Rex API revision 31, the one Rex 1.0.1 has. On a server with another revision CAO still runs, and cao-server logs a warning at startup.
- The Rex app, if you want to see the terminals. CAO works without it.

## Enable It

```bash
cao config set terminal.backend rex     # persistent
CAO_TERMINAL_BACKEND=rex cao-server     # environment of the cao-server
cao-server --terminal rex               # this run only
```

cao-server starts CAO's Rex server at `<CAO home>/rex/cao.sock` when it isn't running (the CAO home is `CAO_HOME_DIR`, by default `~/.aws/cli-agent-orchestrator`). The server keeps running when cao-server stops. After a restart of the machine, the next cao-server starts it again, and Rex restores its sessions and the agents it can start again, such as Claude Code in the same conversation; the full reference has the one Rex config line this needs. `terminal.rex_server` (`CAO_REX_SERVER`) names another server instead, as `rex -S` takes it; CAO never starts that one.

## Show It in the App

In the Rex app, choose **Add Remote Host…** and enter `unix://<CAO home>/rex/cao.sock` with the full path, such as `unix:///Users/you/.aws/cli-agent-orchestrator/rex/cao.sock`. cao-server logs the exact address at startup. The app lists the server as a host named `cao.sock`, apart from your own sessions. From a shell, pass the same address to `rex -S`.

Check it with `GET /health`: `terminal_backend` is `"rex"` and `components["rex"]` is `"ok"`.

## Behavior to Know About

- **Agents come back after a restart.** Rex restores CAO's sessions with their labels, so CAO's terminals keep their ids and inbox. Rex starts Claude Code again in the same conversation; on CAO's own server, a terminal whose agent did not come back within 30 seconds is closed, and the cao-server log names it.
- **Native `error` is ignored**, as on herdr-app: the agent's screen decides, and inbox messages go out on the next `idle` or `done`.
- **Inbox delivery waits about 10 seconds after a turn ends**, the same completion wait as on the other backends. An agent that reports no program status gets its messages when its screen title or front program changes, or else from CAO's periodic sweep, about every 30 seconds.
- **One request at a time.** All of a cao-server's requests share one `rex do` child. A request the server leaves unanswered holds the others for up to 15 seconds; then CAO starts a new child.
- **Rename and move tabs freely.** CAO finds a terminal by its block label, so you can rename tabs and sessions in the app and move a tab to another session.
- **All agents in one Rex session.** Set `terminal.rex_session` (`CAO_REX_SESSION`) to a name, and every CAO session opens its tabs in the Rex session with that name.
- **A tab you close in the app ends the terminal in CAO**, as when its agent exits.
- **No terminal attach.** `cao attach` asks the Rex app to show the session, and the browser terminal is not available.
- **Saved environment.** Rex saves each session, including the environment CAO gives its terminals, in plain text under its state directory. Don't forward secrets with `--env`.

The [full reference](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/rex.md) covers more, including the labels CAO uses, restore after a restart, another server, and history depth.

## Troubleshooting

```bash
S=unix://<CAO home>/rex/cao.sock    # or your terminal.rex_server value
rex -S $S ls                        # list the sessions on CAO's server
rex -S $S server status             # check the server
rex -S $S events --all --json       # see the events CAO follows
rex -S $S server logs               # why an agent did not come back after a restart
```

If cao-server was started inside a Rex terminal, it ignores the inherited `REX_BLOCK`, `REX_SESSION`, `REX_CLIENT` and `REX_SERVER`, so it always talks to its own server or to the one `terminal.rex_server` names. A `rex: the server supports API revisions` warning in the cao-server log means the server's API revision is not the one CAO was tested against.
