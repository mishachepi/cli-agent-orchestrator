# Rex backend

> **Experimental.** The `rex` backend is opt-in. The default backend is [tmux](tmux.md).

## What it is

With the `rex` backend, CAO runs its terminals on a [Rex](https://www.superlogical.com/rex/docs/what-is-rex) server, and the Rex app shows them: one Rex session per CAO session, named after it, and one window (a tab in the app) per CAO terminal, named after the CAO window. Those names are where a terminal starts: you can rename tabs and sessions in the app and move a tab to another session, and CAO still reaches the same terminal. CAO runs a Rex server of its own, apart from the one the app starts for your own terminals, as the herdr-app backend runs its own herdr-core session. Add that server to the Rex app as a host, and you watch and type into CAO's agents like any other Rex terminal.

Programs that report their state with Rex's program status (OSC 7501), such as Claude Code, tell CAO when they are working, blocked, idle, or done, so CAO delivers inbox messages from the Rex server's event stream instead of polling terminal output.

## Prerequisites

- Rex 1.0.1 or later on the machine where CAO runs. CAO runs the `rex` CLI: `terminal.rex_binary` if set, else `rex` on `PATH`, else, on macOS, the copy inside `/Applications/Rex.app`.
- CAO was tested against Rex API revision 31, the one Rex 1.0.1 has (`rex version` prints it). On a server with another revision CAO still runs, and cao-server logs a warning at startup.
- The Rex app, if you want to see the terminals. CAO works without it.

## Enable it

Pick one:

- `cao config set terminal.backend rex`
- `CAO_TERMINAL_BACKEND=rex` in the cao-server's environment
- `cao-server --terminal rex`

Settings, each with its environment variable:

| Setting | Env | Default | What it does |
|---|---|---|---|
| `terminal.rex_server` | `CAO_REX_SERVER` | `""` | Another server for CAO to use, as `rex -S` takes it (`unix:///path/rex.sock`, `ssh://host`). Empty: CAO's own server. |
| `terminal.rex_binary` | `CAO_REX_BINARY` | `""` | The `rex` CLI to run. Empty: `rex` on `PATH`, then Rex.app's copy. |
| `terminal.rex_session` | `CAO_REX_SESSION` | `""` | The name of one Rex session for every CAO session to open its tabs in. Empty: a Rex session per CAO session, named after it. |

Check it took effect with `GET /health`: `terminal_backend` is `"rex"`, and `components["rex"]` is `"ok"` when CAO finds the `rex` CLI (`"unavailable"` otherwise).

## Show it in the app

In the Rex app, choose **Add Remote Host…** and enter the address of [CAO's own server](#caos-own-server), `unix://<CAO home>/rex/cao.sock` with the full path, such as `unix:///Users/you/.aws/cli-agent-orchestrator/rex/cao.sock`. cao-server logs the exact address at startup: `rex: to see CAO's terminals in the Rex app, choose "Add Remote Host…" there and enter: unix://…`. The app lists the server as a host named `cao.sock`, apart from your own sessions. Do this once: the address stays the same.

From a shell, pass the same address to `rex -S`, as in `rex -S unix://<CAO home>/rex/cao.sock ls`. `rex hosts add cao unix://<CAO home>/rex/cao.sock` gives it a label for the CLI, so `rex -S cao ls` works.

## CAO's own server

With `terminal.rex_server` empty, CAO uses a Rex server at `<CAO home>/rex/cao.sock`. The CAO home is `CAO_HOME_DIR`, by default `~/.aws/cli-agent-orchestrator`. cao-server starts that server when it isn't running, and at every start it logs the address to add to the Rex app. It never uses or starts your own server, the one the Rex app starts.

- **It outlives cao-server.** Stopping or restarting cao-server leaves the Rex server and its agents running, and the next cao-server finds them. Stop the server with `rex -S unix://<CAO home>/rex/cao.sock server stop`, which ends every terminal on it.
- **It restores its sessions.** Session restore, Rex's default, stays on: after the server stops or the machine restarts, the next cao-server starts the server again, and Rex brings back its sessions and the agents it can start again. See [After a restart](#after-a-restart). Its state is under `<CAO home>/rex/state`.
- **It has no session limits.** Rex's limits on sessions and on windows per session (64 each) are off (`--max-sessions=0`, `--max-windows=0`, `--max-blocks=0`).
- **It reads your Rex config.** The server loads your `init.lua` like any Rex server of your account, so your key bindings work in CAO's sessions.
- **The socket path must fit.** A Unix socket path holds at most 103 bytes. With a longer `<CAO home>/rex/cao.sock`, cao-server stops at startup and says so: use a shorter `CAO_HOME_DIR`, or name a server in `terminal.rex_server`.

### After a restart

Start cao-server again. It starts the Rex server, and Rex [restores](https://www.superlogical.com/rex/docs/features/session-restore) the sessions it saved: every terminal comes back as a shell in its directory, with its label and the environment CAO gave it, and without its scrollback. CAO finds its terminals by their labels, so they keep their ids, their inbox, and their place in the session.

Rex then starts the agent again in the terminals where it may:

- **Claude Code** comes back in the same conversation (`claude --resume <id>`), with the flags CAO started it with. A turn that was running is not continued: the agent waits at its prompt. Two things must be in place:
  - Rex's Claude Code hook, which `rex skill setup` installs. It reports how to start the session again.
  - A Rex trust rule that accepts every flag of the command. Rex's built-in `claude` rule doesn't list `--append-system-prompt-file`, which CAO passes, so add this line to your Rex config (`~/.config/rex/init.lua`), then run `rex -S unix://<CAO home>/rex/cao.sock config reload` if the server is running:

    ```lua
    rex.set("resume.trust.claude.flags.--append-system-prompt-file", { "keep", values = 1 })
    ```

- **Other agents** come back only if they report a resume command to Rex and a trust rule accepts it. Rex's [session restore page](https://www.superlogical.com/rex/docs/features/session-restore) lists which do.

A terminal whose agent did not come back is a bare shell. CAO gives a restored terminal 30 seconds to get past its shell, then closes it, and removes a session left empty; the cao-server log names each one (`no agent came back in restored terminal`). Launch those agents again. CAO does this only right after it started its own server; a `cao` command that started it waits for this before it exits.

To start without the saved sessions, stop the server with `rex -S unix://<CAO home>/rex/cao.sock server stop --discard --state-dir <CAO home>/rex/state` before you start cao-server.

### Another server

Set `terminal.rex_server` to use a server you run yourself. CAO never starts it: when it doesn't answer, cao-server stops at startup and says so. To put CAO's sessions next to your own in the app, name your own server, whose address `rex server status` prints as `endpoint`. On a shared server CAO still touches only its own blocks, but Rex's limits then apply to CAO's sessions too. That server restores CAO's sessions like its own, and CAO does not close the restored terminals whose agent did not come back: shut those sessions down yourself.

## How CAO uses the server

- **Labels.** Each CAO terminal is one terminal block whose label is `cao:<home>:<terminal_id>`. `<home>` is the first 16 hex digits of the SHA-256 of the cao-server's resolved CAO home directory (`CAO_HOME_DIR`), as on the herdr-app backend. CAO reads, types into, and closes only blocks with its own label. Your sessions, your tabs inside a CAO session, and another cao-server's blocks are never touched. A Rex session is CAO's only while it holds CAO's blocks: CAO never opens a window in a session without them, even one with a CAO session's name.
- **Names.** CAO finds a terminal by that label, not by what the app shows. The session and window names CAO uses (`cao session send`, `GET /terminals/{terminal_id}`) are the ones in its own records, and they don't change when you rename a tab or a session in the app, move a tab to another session, or put two terminals side by side in one tab. A new terminal of a CAO session opens in the Rex session that holds the session's oldest terminal, so workers follow a supervisor you moved.
- **Sessions.** Rex allows two sessions with one name; CAO refuses to create a CAO session whose name already has CAO terminals. A Rex session of yours that happens to have a CAO session's name is not CAO's, and CAO creates its own next to it. When CAO kills a session it closes its own blocks and removes the Rex session only if nothing else is left in it.
- **Environment.** Each terminal runs your login shell in the Rex server's environment. CAO's own server gets the environment of the cao-server that starts it, as on herdr-app, without provider session variables (`CLAUDECODE`, `CODEX_*` and the like). It keeps that environment until it stops: to apply a change, such as a new `PATH` entry, stop the Rex server and start cao-server again. On top of the server's environment each terminal gets CAO's server variables (`CAO_API_HOST`, `CAO_API_PORT`, `CAO_HOME_DIR`), the forwarded `--env` values (with the same blocked keys and size cap as tmux), `REX_SERVER` (so `rex` inside the terminal reaches the same server), `CAO_TERMINAL_ID`, `CAO_SESSION_NAME`, and `HISTFILE=/dev/null`. Your shell's startup files run last and can reorder `PATH`.
- **Saved environment.** A Rex server that restores sessions saves each session to disk, including the environment CAO gives each terminal and the command that starts its agent again, in plain text under the server's state directory (`<CAO home>/rex/state` for CAO's own server; files are `0600`, directories `0700`). Rex has no setting to leave the environment out. Don't forward secrets with `--env`; let the agent read them from its own config or keychain.
- **Connections.** CAO talks to the server through the `rex` CLI and never speaks its socket protocol. One long-lived `rex do` child carries every request: a short Lua script reads one JSON request per line and answers each with `rex.call`. It reaches every session without joining any (`session.attach_all`), so the Rex app doesn't list it as a client of your sessions. Requests go one at a time: one the server leaves unanswered holds the others for up to 15 seconds, then CAO ends that child and starts a new one. A second child, `rex events --all --json`, carries the event stream. Each key press after a paste (Enter, Escape, Ctrl+C) runs `rex send-key` once.
- **Input.** A message is pasted (Rex wraps it in bracketed-paste markers when the program asks for them), then Enter is pressed after the submit delay. Text sent without Enter is typed as is. Keys sent by name (`POST /terminals/{terminal_id}/key`) take tmux names, which CAO turns into Rex's: `C-c` is `ctrl+c`, `M-x` is `alt+x`, and an upper-case letter is `shift+` the letter, since Rex ignores a key's case.
- **Output.** CAO reads up to 10000 lines of history per terminal. Rex keeps about 64 MiB of scrollback per terminal, about 35000 lines at CAO's 220 columns and fewer in a wider window, so 10000 holds up to about 750 columns. Rex formats the whole scrollback for every read (about 20 ms at 35000 lines), but only the tail CAO needs travels.
- **Status.** CAO reads the block's program status records. A `blocked` record wins, so an agent idle at its prompt while one of its workers waits for permission reads as waiting. Otherwise the program's own state counts: Claude Code is busy while it waits for a background agent or workflow, and free once its turn ended and only a background command or monitor still runs. Rex keeps the records after the program that wrote them exits, so while the terminal's shell is back at the front CAO ignores them. A program that reports nothing falls back to reading its screen, as on tmux.
- **Events.** CAO follows `rex events --all --json`. A terminal whose program exits, whose block is closed, or whose session is destroyed is torn down in CAO. Rex reports a tab moved to another session as closed in the session it left, so CAO first looks for the block on the server: one that some session still shows has moved, and its terminal stays. A session left empty by such a move is removed. Each time the stream connects, CAO closes live blocks with its own label that have no CAO row. It leaves alone rows with no block: Rex keeps no record of closed blocks, so the exact cleanup proves those gone one by one.
- **Changing `CAO_HOME_DIR`.** The label's `<home>` comes from it, so a cao-server with a new home doesn't see the blocks of the old one: it neither reconciles nor closes them. Close those sessions in the app, or start cao-server with the old home once and kill them.

## Behavior to know about

- **All agents in one Rex session.** With `terminal.rex_session` set, say to `agents`, every CAO session opens its terminals as tabs of the Rex session with that name. CAO makes that session when none has the name, and uses yours when you have one. Of several with the name it takes the one that holds most CAO terminals. A session's workers still open next to its oldest terminal, so they follow a tab you moved out. `cao shutdown` closes only that CAO session's tabs, and the Rex session goes with its last tab. `cao attach` shows the Rex session and selects the CAO session's first tab. The setting is read when cao-server starts and changes where new CAO sessions open: terminals that already run stay where they are.
- **Rename and move tabs freely.** A tab's title and its session's name are yours to change, and a tab can move to any session on the same server, your own included. `cao shutdown` closes a CAO session's terminals wherever they are and leaves your tabs and their sessions alone. A block taken out of every window (Rex's `session.detach_block`) is out of CAO's sight until it is placed in a window again.
- **A terminal you close in the app ends in CAO.** Closing a CAO tab closes its block, and CAO tears the terminal down as it does when an agent exits.
- **Native `error` is ignored**, as on herdr-app: the agent's screen decides, and inbox messages go out on the next `idle` or `done`.
- **Inbox delivery waits about 10 seconds after a turn ends**, the same completion wait as on the other backends. An agent that reports no program status gets its messages when its screen title or front program changes (Rex's `title_changed` and `process_changed` events), or else from CAO's periodic sweep of pending messages, about every 30 seconds.
- **No terminal attach.** Rex has no terminal attach client, so `cao attach` asks the Rex app to show the session when exactly one app is connected to the server CAO uses (the app must allow remote control), and otherwise says to open it in the app. The browser terminal is not available on this backend.
- **One tab per terminal.** `terminal.spawn_mode: "pane"` is a tmux feature; on Rex each terminal has its own window.
- **New terminals are 220 by 50**, like a tmux window, until the app shows them and sizes them to its window.

## Not supported

| Feature | On the other backends | On Rex |
|---|---|---|
| Role labels (`cao.profile`, `cao.caller`) | herdr-app writes them on each terminal | A block has one label, which holds CAO's identity. Read `agent_profile` and `caller_id` from `GET /terminals/{terminal_id}`. |
| `cao.waiting` | herdr-app writes the number of open delegation edges | Not written. |
| `cao attach` in a terminal | tmux, herdr | Rex has no terminal attach client: CAO asks the app to show the session. |
| Browser terminal (web attach) | tmux, herdr | Not available. |
| `terminal.spawn_mode: "pane"` | tmux | Each terminal has its own window. |
| `pipe-pane` logging | tmux | Not needed: the event stream drives the inbox. |

## Troubleshooting

- These commands take the address of the server CAO uses: `S=unix://<CAO home>/rex/cao.sock`, or your `terminal.rex_server` value.
- List sessions: `rex -S $S ls`. Look inside one: `rex -S $S session inspect <session>`.
- See what CAO sees: `rex -S $S events --all --json`.
- Check the server: `rex -S $S server status`.
- If terminals misbehave after a Rex update, look in the cao-server log for `rex: the server supports API revisions`: it means the server's API revision is not the one CAO was tested against.
- If cao-server was started inside a Rex terminal, CAO ignores the inherited `REX_BLOCK`, `REX_SESSION`, `REX_CLIENT`, and `REX_SERVER`, and talks to its own server, or to the one `terminal.rex_server` names.
- An agent did not come back after a restart: `rex -S $S server logs` says why in a `not resuming saved program` line, such as `trust_reason=flag_not_listed`. For a running terminal, `rex -S $S block call -b <block> program_resume_records` shows the command a restart would run, and whether a rule trusts it.
- cao-server reconnects by itself when the Rex server restarts under it. CAO starts its own server only when it sets up the backend and finds none: cao-server at startup, or a `cao` command that works on terminals itself, such as `cao schedule run`.
- A program that cao-server finds on its `PATH` isn't found in a terminal: the Rex server was started with another environment. Stop it (`rex -S $S server stop`, which ends its terminals) and start cao-server again.
