# Clockify for Omarchy

A full-featured [Clockify](https://clockify.me) time tracker, analytics dashboard, and workspace controller for the [Omarchy](https://omarchy.org) bar.

<p align="center"><img src="preview.png" alt="Clockify Tracker and analytics Dashboard panels showing the live timer, quick actions, KPI cards, daily activity chart, and project breakdown" width="840"></p>

## What it does

- **Live bar pill.** Shows the Clockify icon dimmed when idle, or live `H:MM:SS` elapsed time (and optional active task label) while a timer runs. Hover for task, project, elapsed time, today's total, and this week's total. Left-click opens the panel, right-click toggles start/stop, middle-click refreshes.
- **Personal API Key (recommended) or Explicit Clockify Desktop Opt-In.** Store a personal API key (`0600` in `~/.config/omarchy/clockify.json` or `$CLOCKIFY_API_KEY`) for always-on background sync and full editing, or explicitly opt in to a read-only Clockify Desktop session that reads its access token in memory without refreshing or copying tokens to disk.
- **Full Timer & Running Entry Control.** Start, switch, stop, split (`Split`), or discard timers. Live-edit the currently running entry's description, project, task, tags, billability, start `HH:MM` (with `▲`/`▼` arrows, Up/Down keys, or wheel stepping), configurable dual `Elapsed:` nudge buttons (`±timeStepMinutes` / `±quickStepMinutes` with one-click reset), or **Stop -Xm** without stopping first.
- **Manual Time Entry, Time Steppers & Weekly Timesheet.** Switch between **Timer**, **Manual Entry** (`DateSpinField` + `TimeSpinField` with configurable minute step and one-click rounding, plus `Shift` for `±1m` and `Ctrl` for `±1h`), and **Timesheet** (7-day project matrix with daily totals and click-to-log cells). Track daily and weekly hour targets directly on the Today / Week summary cards.
- **Interactive Analytics Dashboard.** Browse `Day`, `Week`, `Month`, `Year`, `All`, or `Custom` date ranges with `‹` / `›` period stepping, configurable duration display (`Compact`, `Full`, `Decimal`), toggleable grouping of identical same-day entries (`N×` badge with expandable rows), 4 KPI cards, an interactive activity bar chart, a stacked distribution bar (`By Project`, `By Task`, `By Tag`, `By Day`), multi-filter controls, paginated date groups, and CSV export to `~/Downloads/`.
- **Workspace & Resource Management.** Filter, create, start from, archive, mark tasks Done, or delete **Projects**, **Tasks**, **Tags**, and **Clients** from the Manage tab, and switch between Clockify **Workspaces**.
- **Pomodoro & Idle Automation.** Built-in Pomodoro focus/break cycle with optional timer auto-sync (`Start` starts focus timer, `Break` stops it, `Skip` jumps phase) plus idle reminder notifications and auto-stop limits for forgotten timers.
- **Fast Caching & Parallel Sync.** Non-sensitive metadata and recent entries cache (`0600` in `~/.config/omarchy/clockify-cache.json`) gives instant startup prefill, 14-day incremental background sync (single windowed `time-entries` request), parallel `--full` fetching, and single-request mutation updates.
- **Free-Plan Quota Resilience & Offline Queue.** Background refresh defaults to `10 req/hr` (`360s`, editable `0`–`60` under **Settings → Account & API** when using an API key; `0` = manual only) with a live `X/30 req` rolling 1-hour counter (`0600` in `~/.config/omarchy/clockify-quota.json`, configurable `hourlyRequestLimit`, toggleable via **Show API quota counter in footer**) and automatic HTTP `429` backoff. Any timer or entry mutation that hits `429` is saved with frozen UTC timestamps in `~/.config/omarchy/clockify-pending.json` (`0600`), compacted locally (e.g., Start + Stop collapses to a single manual entry; Start + Discard cancels out), overlaid immediately onto the UI/totals, and synced FIFO automatically or via **Sync Now** (with **Clear** to discard queued changes if needed). A create or edit whose outcome Clockify did not confirm is never re-sent automatically: the entry is re-read, and anything still unclear is shown as a conflict where you choose **Use** on a listed matching entry, **Retry Sync** to send it again, or **Clear**. Each answer is bound to the conflict and queue on screen and is refused if either changed, or if the matching entries on Clockify changed since they were listed.
- **Bounded Paste.** No text field uses Qt's native paste, which reads the whole clipboard on the shell's GUI thread. Ctrl+V, Shift+Insert, the right-click **Paste** and middle-click (primary selection) run `clipboard.py` in a separate process instead: `wl-paste` is read for at most 16 KB within 2 s and killed on either limit, and nothing is inserted (a short note says why) if the clipboard is larger, slower, or not UTF-8 text. Line breaks become spaces, and every field caps typed and pasted text (5000 characters for descriptions, 250 for names, 512 for API keys). Every input is a single-line `TextEdit` (`SingleLineEdit.qml`), never a `TextInput`/`TextField`: on Qt 6.11 and 6.12.0 a writable `TextInput` reads the whole clipboard offer on the shell's GUI thread each time the clipboard changes. The project/task/tag pickers and number fields are local copies of the shell's controls built on that input. API key fields draw a dot over each character, cannot be selected or copied, and tell input methods the text is hidden.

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
omarchy-shell io.github.abdulrahmanhr.clockify toggle
omarchy-shell io.github.abdulrahmanhr.clockify toggleTimer
omarchy-shell io.github.abdulrahmanhr.clockify startTimer "Write docs" ""
omarchy-shell io.github.abdulrahmanhr.clockify stopTimer
omarchy-shell io.github.abdulrahmanhr.clockify discardTimer
omarchy-shell io.github.abdulrahmanhr.clockify status
omarchy-shell io.github.abdulrahmanhr.clockify debug
```

Direct CLI usage:

```bash
./clockify.py status --full | jq
./clockify.py start --description "Deep work" --project <project-id> --task <task-id> --billable
./clockify.py update-running --adjust-minutes 5
./clockify.py split-running --minutes-ago 5
./clockify.py add-manual --date today --start 09:00 --end 10:30 --description "Planning"
./clockify.py set-config --time-step-min 1 --quick-step-min 5 --duration-format full --daily-target-hours 8 --weekly-target-hours 40 --refresh-per-hour 10 --hourly-limit 30
./clockify.py sync-pending
./clockify.py sync-pending --adopt-entry <entry-id> --expected-op <op-id> --conflict-token <token>   # confirm a listed entry is your unconfirmed create (op/token from status: pendingConflictOpId/pendingConflictToken)
./clockify.py export-csv --start-date 2026-11-01 --end-date 2026-11-30
```

## Tests

```bash
python3 -m unittest discover -s test -v   # includes headless Qt Quick tests when qmltestrunner (Qt 6) is installed
CLOCKIFY_WAYLAND_PROBE=1 python3 -m unittest test.test_clipboard.WaylandClipboardProbeTests -v   # needs sway + wl-copy; QT_ROOT=<extracted Qt 6.12.0> adds the stalling control
omarchy plugin validate .
```

## Remove

```bash
omarchy plugin disable io.github.abdulrahmanhr.clockify
omarchy plugin remove io.github.abdulrahmanhr.clockify
rm -f ~/.config/omarchy/clockify.json ~/.config/omarchy/clockify-cache.json ~/.config/omarchy/clockify-quota.json ~/.config/omarchy/clockify-pending.json ~/.local/bin/clockify-ctl
```

## License

MIT — see [`LICENSE`](LICENSE).
