# Clockify for Omarchy

A full-featured [Clockify](https://clockify.me) time tracker, analytics dashboard, and workspace controller for the [Omarchy](https://omarchy.org) bar.

<p align="center"><img src="preview.png" alt="Clockify Tracker and analytics Dashboard panels showing the live timer, quick actions, KPI cards, daily activity chart, and project breakdown" width="840"></p>

## What it does

- **Live bar pill.** Shows the Clockify icon dimmed when idle, or live `H:MM:SS` elapsed time (and optional active task label) while a timer runs. Hover for task, project, elapsed time, today's total, and this week's total. Left-click opens the panel, right-click toggles start/stop, middle-click refreshes.
- **Personal API Key (recommended) or Explicit Clockify Desktop Opt-In.** Store a personal API key (`0600` in `~/.config/omarchy/clockify.json` or `$CLOCKIFY_API_KEY`) for always-on background sync and full editing, or explicitly opt in to a read-only Clockify Desktop session that reads its access token in memory without refreshing or copying tokens to disk.
- **Full Timer & Running Entry Control.** Start, switch, stop, split (`Split`), or discard timers. Live-edit the currently running entry's description, project, task, tags, billability, start `HH:MM` (with `▲`/`▼` arrows, Up/Down keys, or wheel stepping), configurable dual `Elapsed:` nudge buttons (`±timeStepMinutes` / `±quickStepMinutes` with one-click reset), or **Stop -Xm** without stopping first.
- **Manual Time Entry, Time Steppers & Weekly Timesheet.** Switch between **Timer**, **Manual Entry** (`DateSpinField` + `TimeSpinField` with configurable minute step and one-click rounding, plus `Shift` for `±1m` and `Ctrl` for `±1h`), and **Timesheet** (7-day project matrix with daily totals and click-to-log cells). Track daily and weekly hour targets directly on the Today / Week summary cards.
- **Interactive Analytics Dashboard.** Browse `Day`, `Week`, `Month`, `Year`, `All`, or `Custom` date ranges with `‹` / `›` period stepping, configurable duration display (`Compact`, `Full`, `Decimal`), toggleable grouping of identical same-day entries (`N×` badge with expandable rows), 4 KPI cards, an interactive activity bar chart, a stacked distribution bar (`By Project`, `By Task`, `By Tag`, `By Day`), multi-filter controls, paginated date groups, and [CSV export](#csv-export). History is [limited](#history-limit).
- **Workspace & Resource Management.** Filter, create, start from, archive, mark tasks Done, or delete **Projects**, **Tasks**, **Tags**, and **Clients** from the Manage tab. Switch between Clockify **Workspaces** under **Settings → Workspace**.
- **Pomodoro & Idle Automation.** Built-in Pomodoro focus/break cycle with optional timer auto-sync (`Start` starts the focus timer, the break stops it, `Skip` jumps phase), plus idle reminder notifications and auto-stop limits for forgotten timers. **Enable Pomodoro** in Settings (on by default) turns the whole Pomodoro feature off and stops a running session.
  - A session controls timers only in the account and workspace it was started in. After a change of either, or an attempted change whose outcome is unknown (for example offline), the countdown and notifications go on, but the session leaves timers alone until you start Pomodoro again.
  - An automatic start never stops or replaces a timer that is already running, and is never saved for later: if Clockify cannot confirm that no timer is running (offline, rate limit), nothing is started.
- **Hour Targets.** Daily (`0`–`24`) and weekly (`0`–`168`) targets accept fractions such as `7.5`.
- **Fast Caching & Parallel Sync.** Non-sensitive metadata and recent entries cache (`0600` in `~/.config/omarchy/clockify-cache.json`) gives instant startup prefill, 14-day incremental background sync (single windowed `time-entries` request), parallel `--full` fetching, and single-request mutation updates.
- **Free-Plan Quota Resilience.**
  - Background refresh defaults to `10 req/hr` (`360s`). With an API key it is editable `0`–`60` under **Settings** (**Auto-refresh / hr**; `0` = manual only).
  - A rolling 1-hour request counter (`0600` in `~/.config/omarchy/clockify-quota.json`) shows how much of **Hourly API limit** (`0`–`5000`, default `30`, `0` = no limit) is left. **Show API quota counter in footer** toggles it.
  - The limit does not block or slow requests. Its only other effect is at shell start: if the counter is already used up, background refresh waits 1 to 15 minutes. Otherwise it pauses only when Clockify answers HTTP `429`.
- **Rate-Limit Queue.**
  - A timer or entry change that hits `429` is saved with frozen UTC timestamps in `~/.config/omarchy/clockify-pending.json` (`0600`) and shown in the UI and totals right away.
  - The queue is compacted (Start + Stop becomes one manual entry; Start + Discard cancels out) and synced in order, automatically or via **Sync Now**. **Clear** discards it.
  - A create or edit whose outcome Clockify did not confirm is never re-sent automatically: the entry is re-read, and anything still unclear is shown as a conflict where you choose **Use** on a listed matching entry, **Retry Sync** to send it again, or **Clear**. Each answer is bound to the conflict and queue on screen and is refused if either changed, or if the matching entries on Clockify changed since they were listed.
  - An unconfirmed **stop** is treated differently. The entry is re-read; if it is still running, the stop is sent once more, rebuilt from what was just read. If that is also unconfirmed you get an error and should refresh to check. A queued stop stays in the queue and is re-checked on the next sync.
- **Set-Aside Changes.** If a key or workspace change is interrupted and the helper cannot tell what to do with the old queue, it keeps it aside and shows a banner. **Restore** puts it back (only offered while the same account and workspace are active and nothing else is queued), **Discard** deletes it, and **Retry** finishes a Discard or Restore that did not complete.
- **Bounded Paste.** No text field uses Qt's native paste, which reads the whole clipboard on the shell's GUI thread.
  - Ctrl+V, Shift+Insert, right-click **Paste** and middle-click (primary selection) run `clipboard.py` in a separate process: `wl-paste` is read for at most 16 KB within 2 s and killed on either limit.
  - Nothing is inserted (a short note says why) if the clipboard is larger, slower, or not UTF-8 text. Line breaks become spaces.
  - Fields cap typed and pasted text (5000 characters for descriptions, 250 for names, 512 for API keys).
  - API key fields (`SecretEdit.qml`) are a plain `Item`, not a text control: no text document, dots drawn by the field itself, no input method, nothing selectable or copyable, and exposed to accessibility only as a password field with its label.
  - Every other input is a single-line `TextEdit` (`SingleLineEdit.qml`), never a `TextInput`/`TextField`: on Qt 6.11 and 6.12.0 a writable `TextInput` reads the whole clipboard offer on the shell's GUI thread each time the clipboard changes. The project/task/tag pickers and number fields are local copies of the shell's controls built on that input.

### CSV export

- **Export CSV** on the Dashboard writes the current date range and filters to `clockify-report-<start>_to_<end>.csv`.
- Folder: `$XDG_DOWNLOAD_DIR`, else `XDG_DOWNLOAD_DIR` from `user-dirs.dirs`, else `~/Downloads`.
- If the file already exists, the panel asks **Replace** or **Cancel**. The CLI refuses unless you pass `--overwrite`.

### History limit

The panel loads about the last 365 days and keeps at most 500 entries, newest first. `All` and totals in long ranges only cover what was loaded. A `Custom` range can reach further back, with the same 500-entry cap.

A CSV export with dates fetches those dates from Clockify itself, so it does not depend on what the panel has loaded. The same cap applies: only the newest 500 entries of the range are considered, and the filters are applied after that.

## Panel Hotkeys

| Key | Action |
| --- | --- |
| `S` | Start / stop the timer |
| `R` | Refresh |
| `1` `2` `3` `4` | Tracker, Dashboard, Manage, Settings |
| `Tab` / `Shift+Tab` | Move to the next / previous bar panel |
| `Esc` | Close the running or entry editor, else close the panel. In a text field, leave the field; in the description of the history entry editor, close that editor |

Letter and number keys are ignored while a text field or picker has focus.

## Install

```bash
omarchy plugin add https://github.com/AbdulrahmanHR/omarchy-clockify --enable
```

Requires only `python3` (shipped with Omarchy) — no external Python packages or background daemons, and runs entirely in user space.

For terminal CLI access outside the bar, you can optionally symlink `clockify.py`:

```bash
ln -sf ~/.config/omarchy/plugins/io.github.abdulrahmanhr.clockify/clockify.py ~/.local/bin/clockify-ctl
```

### Updating

```bash
omarchy plugin update io.github.abdulrahmanhr.clockify
omarchy restart shell
```

## Authentication

Clockify credentials are never read automatically from Clockify Desktop without your consent. **We recommend a Personal API Key.**

| | **Personal API Key (recommended)** | **Clockify Desktop session (opt-in)** |
| --- | --- | --- |
| Works with Clockify Desktop closed or hidden | Yes | No, it needs the Desktop app running **and** recently opened |
| Lifetime | Until you revoke it | 60-minute access token |
| Start / stop / split / edit / manage | Yes | No, read-only |
| Setup | Paste a key once | One click, no key |

1. **Personal API Key (recommended):** Open the panel and paste your API key (use **Get API Key** to jump to Clockify → **Preferences → Advanced → API**, or open <https://app.clockify.me/user/preferences#advanced>). It is stored in `~/.config/omarchy/clockify.json` with `0600` permissions, or set `$CLOCKIFY_API_KEY`. Treat the key like a password; **Forget API Key** in Settings removes it.
2. **Clockify Desktop session (explicit opt-in, read-only):** Click **Desktop Session (Read-Only)** (or run `./clockify.py connect-desktop`) to opt in (`"useDesktopSession": true`). The helper reads the active access JWT from `~/.config/Clockify/Local Storage/leveldb/` strictly in memory and never refreshes or stores Desktop tokens. Clockify Desktop only refreshes its 60-minute token while its window is opened, so after about an hour in the background the widget shows **Desktop session expired** and reconnects automatically once Desktop refreshes. You can switch to an API key at any time from **Settings → Use API Key**. Click **Disconnect Desktop Session** (or run `./clockify.py clear-key`) to opt back out.

**Replacing or forgetting a key, and connecting or disconnecting Desktop, deletes changes that were not sent yet.** While there are any, this is refused until you sync or clear them, or confirm deleting them: the panel asks with **Discard & continue**, on the command line see [Changing the account](#changing-the-account).

### Read-only Desktop session

- The panel shows a notice with an **Add API key** button and hides the controls that change data.
- Anything that would write to Clockify (timer, entries, projects, tasks, tags, clients) is refused; Pomodoro and idle automation leave the timer alone. The message is **Read-only Clockify Desktop session: add an API key in Settings to make changes**.
- Pomodoro phase notifications still appear.
- Refresh, Dashboard, CSV export, workspace switching and local preferences keep working.

## Widget Settings

Configurable in the bar settings panel or under the widget entry in `~/.config/omarchy/shell.json`:

| Key | Default | Description |
| --- | --- | --- |
| `refreshIntervalSec` | `360` | Fallback polling interval in seconds (`15`–`3600`; `360s` = `10 req/hr`; also tunable via **Auto-refresh / hr** in Settings) |
| `hideWhenIdle` | `false` | Hide the bar pill when no timer is running |
| `showTimerInBar` | `true` | Show live `H:MM:SS` beside the icon while timing |
| `showTaskInBar` | `false` | Include the active task/description in the bar pill |

## Shell IPC & CLI

```bash
omarchy-shell io.github.abdulrahmanhr.clockify <method> [args]
```

| Method | Returns |
| --- | --- |
| `open`, `show`, `close`, `hide`, `toggle` | nothing |
| `setTab <tracker\|history\|manage\|settings>` | `ok` or `invalid tab` (`history` is the Dashboard) |
| `refresh` | `ok` |
| `startTimer <description> <projectId>` | `ok` or `read-only` (pass `""` for no project) |
| `stopTimer`, `toggleTimer`, `discardTimer` | `ok` or `read-only` |
| `status` | `not configured`, `desktop session expired`, `idle, today <duration>`, or the running entry and elapsed time |
| `debug` | JSON with widget state, including the running entry, last error and helper path |

`ok` does not mean the action ran or that Clockify confirmed it. `stopTimer`, `toggleTimer`, `discardTimer` and `refresh` do nothing while another action is running, and `refresh` also while a refresh is running; they still return `ok`. Check with `status` or `debug`.

Direct CLI (`./clockify.py <command>`, or `clockify-ctl`); every command prints JSON. Check `ok` and `error` in it: a command that fails still exits `0`. Only a mistake in the command line exits `2`, with the usage message on stderr as well as the JSON on stdout. `--help` on a command lists all options.

| Command | Main options |
| --- | --- |
| `status` | `--full` (alias `--projects`), `--from-cache`, `--start-date`, `--end-date` |
| `start` | `--description`, `--project`, `--task`, `--tags`, `--start`, `--billable` / `--no-billable`, `--expected-id`; [for automation](#automatic-start-and-stop): `--only-if-idle`, `--expected-workspace`, `--expected-user` |
| `stop` | `--minutes-ago`, `--at`, `--expected-id`; [for automation](#automatic-start-and-stop): `--expected-workspace`, `--expected-user` |
| `split-running` | `--minutes-ago`, `--at`, `--expected-id` |
| `discard` | `--expected-id` |
| `update-running` | `--description`, `--project`, `--task`, `--tags`, `--start`, `--adjust-minutes`, `--billable` / `--no-billable`, `--expected-id` |
| `add-manual` | `--start`, `--end` (required), `--date`, `--description`, `--project`, `--task`, `--tags`, `--billable` / `--no-billable` |
| `continue-entry` | `--id`, `--expected-running-id` |
| `duplicate-entry`, `delete-entry` | `--id` |
| `update-entry` | `--id`, `--description`, `--project`, `--task`, `--tags`, `--date`, `--start`, `--end`, `--billable` / `--no-billable` |
| `create-project` | `--name`, `--client`, `--color`, `--billable` / `--no-billable`, `--public` / `--private` |
| `archive-project` | `--id`, `--archived true\|false` |
| `delete-project`, `delete-tag`, `delete-client` | `--id` |
| `create-task` | `--project`, `--name` |
| `update-task-status` | `--project`, `--id`, `--status ACTIVE\|DONE` |
| `delete-task` | `--project`, `--id` |
| `create-tag`, `create-client` | `--name` |
| `switch-workspace` | `--workspace`, `--discard-queue <token>` ([needed to delete unsent changes](#changing-the-workspace)) |
| `set-key` | reads the API key from stdin; `--discard-queue <token>` ([needed to delete unsent changes](#changing-the-account)) |
| `connect-desktop`, `clear-key` | `--discard-queue <token>` ([needed to delete unsent changes](#changing-the-account)) |
| `sync-pending` | `--user-sync`, `--user-retry`, `--adopt-entry`, `--expected-op`, `--conflict-token`, `--queue-token` |
| `clear-pending` | `--queue-token` |
| `set-aside-queue` | `--action discard\|restore`, `--token` (`setAsideToken` from `status`) |
| `export-csv` | `--start-date`, `--end-date`, `--project`, `--task`, `--tag`, `--billable all\|billable\|non-billable`, `--query`, `--output`, `--overwrite` |
| `set-config` | local preferences, for example `--daily-target-hours 7.5 --hourly-limit 30 --pomodoro false`; `--workspace` (with `--discard-queue <token>`) [changes the workspace](#changing-the-workspace) |

### Automatic start and stop

Options for scripts that start or stop timers without you, as Pomodoro does. Without them, `start` stops the running timer first and both commands act on whatever account is connected.

- `--expected-workspace <id>` and `--expected-user <id>` (`workspaceId` and `userId` from `status`) skip the command unless exactly that workspace and user are in use. An empty ID never matches. A skipped command changes, sends and queues nothing, and returns `ok: false`, `httpStatus: 409` and `automationSkipped: true`.
- `start --only-if-idle` asks Clockify directly before creating the timer whether one is running.
  - If one is, on Clockify or in the local queue, it is left alone and nothing is created: `ok: true` and `automationSkipped: true`, with that timer in `running`.
  - If Clockify cannot confirm it or refuses the new timer (offline, rate limit, server error), the command fails and the start is not queued. Only a timer that was sent but not confirmed is kept, as an [unconfirmed create](#what-it-does).
  - The project and task are not saved as the new defaults.
  - Clockify has no "create only if idle" request, so a timer started elsewhere in the moment between the check and the create cannot be noticed.

### Changing the workspace

`switch-workspace`, `set-config --workspace` and the panel's workspace picker treat another workspace as an account change:

- **The workspace is checked first.** Clockify must list exactly that ID for the connected account. If it does not, or the check fails (no account connected, offline, rejected key, rate limit), the change is refused.
- **Unsent changes are never deleted without a confirmation.** While any change is queued, including one left by another account or held after a failed Clear, the switch is refused. Sync or clear the queue first, or confirm deleting it: the panel asks with **Discard & switch**, on the command line repeat the command with `--discard-queue <token>`. The token names exactly the queue it was issued for; if the queue changed since, the switch is refused again with a new token. A damaged queue file always blocks the switch until you move it aside.
- After a switch the local cache is deleted, and the default project, task and tags are reset, except those given in the same `set-config` command.
- The change waits up to 20 seconds for a running sync.

If the change is refused or cannot be saved, nothing changes: the workspace, the queue and the other preferences in the same `set-config` command stay as they were. A switch refused because of unsent changes has these fields in its JSON:

| Field | Value |
| --- | --- |
| `workspaceSwitchBlocked` | `true` (`httpStatus` is `409`) |
| `workspaceSwitchTarget` | the requested workspace ID |
| `workspaceSwitchPendingCount` | number of unsent changes |
| `workspaceSwitchToken` | token for `--discard-queue` |

If the switch itself succeeded but the new workspace could not be loaded (for example because of the rate limit), `switch-workspace` returns `ok: false` with `workspaceSwitched: true`, `workspaceId` and, if known, `workspaceName`; run `status --full` later to load it.

Choosing the workspace already in use keeps the queue and needs no check. If no workspace is saved (key from `$CLOCKIFY_API_KEY`), the one the queue or cache belongs to counts as in use. With `switch-workspace`, choosing the current workspace again also discards a queue left behind by another account, which cannot be sent from here; this needs the same check and confirmation.

### Changing the account

`set-key`, `connect-desktop` and `clear-key` follow the same rule for unsent changes: while any are queued, the command is refused and nothing changes unless `--discard-queue <token>` names exactly that queue. `set-key` and `connect-desktop` check the new credential with Clockify first, so a key that does not work is reported as such. `clear-key` needs no network. A refusal because of unsent changes has these fields:

| Field | Value |
| --- | --- |
| `accountChangeBlocked` | the refused command: `set-key`, `connect-desktop` or `clear-key` (`httpStatus` is `409`) |
| `accountChangePendingCount` | number of unsent changes |
| `accountChangeToken` | token for `--discard-queue` |

If the new credential was saved but the account could not be loaded, `set-key` and `connect-desktop` return `ok: false` with `workspaceSwitched: true` and the new `workspaceId`, `userId` and `userName`, like `switch-workspace`.

A damaged queue file blocks `set-key` and `connect-desktop` until you move it aside. `clear-key` still removes the key: it keeps the damaged file as `clockify-pending.json.damaged-<id>` in the same folder and names it in `note`.

Examples:

```bash
./clockify.py status --full | jq
./clockify.py start --description "Deep work" --project <project-id> --billable
./clockify.py add-manual --date today --start 09:00 --end 10:30 --description "Planning"
./clockify.py sync-pending --adopt-entry <entry-id> --expected-op <op-id> --conflict-token <token>   # confirm a listed entry is your unconfirmed create (op/token from status: pendingConflictOpId/pendingConflictToken)
./clockify.py switch-workspace --workspace <workspace-id> --discard-queue <token>   # delete the unsent changes and switch (token from the refusal: workspaceSwitchToken)
./clockify.py export-csv --start-date 2026-11-01 --end-date 2026-11-30
```

## Tests

```bash
python3 -m unittest discover -s test -v   # includes headless Qt Quick tests when qmltestrunner (Qt 6) is installed
CLOCKIFY_WAYLAND_PROBE=1 python3 -m unittest test.test_clipboard.WaylandClipboardProbeTests -v   # needs sway + wl-copy; QT_ROOT=<extracted Qt 6.12.0> adds the stalling control
omarchy plugin validate .
```

## Remove

**Unsynced queued or set-aside changes are lost** when these files are deleted. Sync or restore them first.

Run this in `bash`; the `{a,b}` lists do not work in every shell.

```bash
omarchy plugin disable io.github.abdulrahmanhr.clockify
omarchy plugin remove io.github.abdulrahmanhr.clockify

d="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy"
rm -f "$d"/clockify.json \
  "$d"/clockify-{cache,quota,pending,confirmed-ids,transition,set-aside,set-aside-op,clear-blocked}.json \
  "$d"/clockify-{pending,clear-blocked}.json.{transition-archive,set-aside} \
  "$d"/clockify-set-aside-op.json.stale-* \
  "$d"/clockify-pending.json.damaged-* \
  "$d"/clockify.lock "$d"/clockify-sync.lock \
  "$d"/.clockify.json.*.tmp \
  "$d"/.clockify-{cache,quota,pending,confirmed-ids,transition,set-aside,set-aside-op,clear-blocked}.json.*.tmp

# failed-Clear marker copy in the runtime directory
[ -n "$XDG_RUNTIME_DIR" ] && rm -f \
  "$XDG_RUNTIME_DIR"/clockify-clear-blocked.json{,.transition-archive,.set-aside} \
  "$XDG_RUNTIME_DIR"/.clockify-clear-blocked.json.*.tmp

# only if you created the optional CLI symlink
[ -L ~/.local/bin/clockify-ctl ] && rm ~/.local/bin/clockify-ctl
```

Exported CSV reports are kept.

## License

MIT — see [`LICENSE`](LICENSE).
