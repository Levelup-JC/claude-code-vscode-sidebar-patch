![Claude Code Sidebar Patch](assets/cover.png)

# Claude Code sidebar patch for VS Code

Local changes to the Claude Code extension (`anthropic.claude-code`) sidebar: group rows in their own color, drag to reorder, two levels of nesting, a model remembered per session, and a prompt to open a new thread when the context is half full.

![sidebar preview](assets/sidebar-preview.png)

The picture is drawn by the script. The session names are made up.

## What it changes

| Change | Behavior |
| --- | --- |
| Group color | An orange wash and a left bar, so a group is not the same color as a session |
| Running | A group with a running or waiting session pulses a deeper orange |
| Unread | A group with an unread finished session stays deep orange, with a thicker bar, and does not move |
| Reorder | Drag a group header. Its sessions move with it |
| Two levels | Drop a group on the middle of another, or use the right-click menu. One level of nesting |
| Drop a session | A session can be dropped anywhere in a group, not only on the header |
| Archive | The Archived sessions block is hidden. The archive list and the transcripts stay |
| Order | Sessions inside a group are ordered by the last message, newest first |
| Time | A session row shows when the last message finished. `MM-DD HH:mm` in the same year, `YYYY-MM-DD HH:mm` across years |
| Model | Picking a model changes this session only. The choice is remembered when the session opens again |
| Context | No auto compact. Past half full, the pie says to open a new thread and sends `/handoff` |

## Requirements

- macOS. The automatic re-run uses a LaunchAgent.
- VS Code with `anthropic.claude-code` installed.
- Python 3. The script uses the standard library only.
- Node.js. The script runs `node --check` on the patched bundle before it writes.

## Install

```bash
git clone https://github.com/<your-account>/claude-code-vscode-sidebar-patch.git
cd claude-code-vscode-sidebar-patch

# 1. See which sub-patches match. Writes nothing.
python3 reapply.py --check

# 2. Load the result in a throwaway VS Code window. Writes only under /tmp.
python3 reapply.py --verify

# 3. Apply to the installed extension.
python3 reapply.py

# 4. Optional: re-apply at login and whenever the extension updates.
#    The agent runs --verify first and skips the install when that fails.
./install-launchagent.sh
```

Then run `Developer: Reload Window` in VS Code.

For the `/handoff` command, copy `optional/handoff.md` to `~/.claude/commands/`.

## How it works

The Marketplace build is minified and replaced on every update. The patch finds its places by structure, not by the minified names.

- Each sub-patch stands alone. An anchor that moved is skipped and named. The rest still apply.
- The whole result is parsed with `node --check` in memory. Nothing is written unless that passes. `node --check` only proves the file parses. A name that exists somewhere in the bundle but not in the function that uses it still parses, and throws `ReferenceError` when the sidebar renders. `--verify` is what catches that.
- `python3 reapply.py --ext-dir <dir>` patches that unpacked extension instead of the one `extensions.json` has enabled.
- `python3 reapply.py --verify` copies the pristine bundle into `/tmp/vsc-test`, patches the copy, and opens it in a VS Code window with its own `--user-data-dir` and `--extensions-dir`. It writes three throwaway transcripts under `~/.claude/projects` so the session list renders, seeds two levels of groups in that window's globalState, and drags one group onto another. Nesting, lifting a child back to the top, reordering, and the right-click items are read back from globalState. The throwaway transcript directory is deleted before the command returns. It prints `PASS` or `FAIL` and kills only the window it started. The installed extension is not touched.
- The LaunchAgent runs `reapply.py --verify-then-apply`. A failed verify leaves the installed bundle as it is and posts a notification.
- `python3 reapply.py --check` does the matching and the syntax check, and writes nothing. It prints one `OK` or `FAIL` line per sub-patch.
- A skipped sub-patch raises a macOS notification with the extension version and the sub-patch name.
- A run that finishes copies the group tree to `~/.config/claude-vscode-group-patch/groups-snapshot.json`, keyed by working directory, with a timestamp, keeping the last few copies. When a group is read back without its `parentId`, or missing a session it used to hold, only the missing piece is filled in. Later edits are left as they are.
- The first write of a file is backed up as `*.bak-before-group-patch`.
- Running the script again is safe. Patching always starts from the `*.bak-before-group-patch` copy, so a repaired sub-patch replaces an older patched copy instead of being skipped. The file is written only when the result differs from what is installed.

An extension update replaces the bundle. The LaunchAgent installed by `install-launchagent.sh` runs the script again when `extensions.json` changes. The log is `~/Library/Logs/claude-code-sidebar-patch.log`. The agent puts `~/.local/node/bin` on `PATH`, because launchd starts with a short one and `node --check` needs node.

## After an update

Run `python3 reapply.py --check`. A `FAIL` line names the sub-patch whose anchor moved. Drag and nesting live in `webview groups`. The hierarchy itself lives in `webview schema`, `webview parent push`, `host schema`, `host parent store` and `host snapshot`. Fix that anchor. Do not copy an old `*.bak-before-group-patch` over the new bundle. The stock build drops `parentId` while the patch is absent, which flattens the tree. Once the patch is back, the read path fills the missing parents and sessions from the snapshot and from the `sessionGroupParents` copy in globalState.

## Known pitfalls

Each of these broke the sidebar once. The script now guards against all of them. Check this list before you trust a `done`.

| Symptom | Cause | Guard |
| --- | --- | --- |
| After an update, groups go flat and drag into a group is gone. The log says `BLOCKED: group list render not found`. | 2.1.336 wrapped each group in its own div and moved the drag handlers into `ws({kind:"group"})`. The old anchor no longer matched, so nothing was patched. | Every sub-patch stands alone and is matched by structure. A miss is named in `--check` and in a notification. The rest still apply. |
| The extension no longer loads after a Reload Window. The session list is blank. | The generated group renderer called `g(div, ...)`: wrong element factory, unquoted tag. It parses, so `node --check` passed, then threw `ReferenceError: div is not defined` on render. | `--verify` loads the patched copy in a throwaway VS Code window and fails on any webview exception. The LaunchAgent only patches the installed copy after `--verify` passes. |
| Sessions drag into groups, but a group will not drop onto another group. | The header component only spreads its `drop` prop onto the button. Handlers passed beside it were ignored, and upstream `onDragOver` only accepts the session MIME type, so the drop was refused. | Group handlers live inside `drop` and fall back to upstream for session drags. |
| A fix is committed and `done` is printed, but the installed extension still behaves the old way. | The installed bundle already carried an older patch. The steps saw their markers and skipped, so the repaired code never landed. | Patching starts from the pristine `.bak` copy every time. After applying, grep the installed `webview/index.js` for the change you expect. |
| A group still will not drag, though every handler tests fine. | `gHead` passed `onDragStart`/`onDragEnd`, but the header component reads `gDragStart`/`gDragEnd`. The drag never set the group drag state. Calling the handlers directly in a test skipped the props, so the test passed. | `--verify` dispatches real `DragEvent`s on the header buttons, so the props are exercised. |

After any update, the order is:

1. `python3 reapply.py --check`. Every line should be `OK`.
2. `python3 reapply.py --verify`. It must print `PASS`.
3. `python3 reapply.py`, then Reload Window.
4. Try by hand: group colour, two levels, drag a session into a group, drag a group onto the middle of another group.

The LaunchAgent runs steps 1 to 3 on its own. Step 4 is yours. Note that `--verify` opens a VS Code window for about a minute and closes it.

## Undo

Each changed file has a `.bak-before-group-patch` beside it. Copy it back over the file and reload the window. Reinstalling the extension also returns the official bundle.

## Limits

- Tested on macOS only.
- The patch follows the plugin's internal structure, so a large update can make an anchor miss. `--check` names it.
- The per-session model memory is in VS Code globalState, on this machine only.

## Disclaimer

This is an unofficial third-party script. It is not written, maintained, or endorsed by Anthropic. It edits the extension files installed on this machine. Judge that for yourself, and follow Anthropic's terms and the extension license. Back up first. It is provided as is, with no warranty.

## Files

```
reapply.py                 the patcher
install-launchagent.sh     installs the LaunchAgent that re-runs it
optional/handoff.md        the optional /handoff command
docs/HANDOVER.md           what changed and why
assets/sidebar-preview.png a drawn preview, with made-up names
assets/cover.png           README cover, AI-generated illustration
```
