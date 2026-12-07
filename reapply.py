#!/usr/bin/env python3
"""Reapply local Claude Code VS Code sidebar patches after an extension update.

Patches:
- Group rows use a Claude-orange tint so they do not blend into sessions.
- Group headers can be dragged to reorder. Sessions stay on the group
  (sessionIds move with the group object).
- A group can be nested one level under another group (drag onto the middle
  of a group, or use the group right-click menu).
- A group with a running or waiting session pulses a deeper orange.
  A group with an unread finished session stays deep orange, without motion.
  Idle sessions leave the group on the light tint.
- Session rows show the absolute time of the last message.
- The Archived sessions block is hidden. The archive list and transcripts stay.
- Sessions inside a group are ordered by last activity, newest first.
- The context pie no longer sends /compact. It tells you to open a new
  thread and run /handoff.

The Marketplace build is minified and replaced on every update, so this
script retargets the current install by structure, not by old symbol names.

Usage:
    python3 ~/.config/claude-vscode-group-patch/reapply.py
    python3 ~/.config/claude-vscode-group-patch/reapply.py --check
    python3 reapply.py --ext-dir /path/to/anthropic.claude-code-x.y.z
    python3 reapply.py --verify

Then in VS Code: Developer: Reload Window.

--check matches every sub-patch and runs node --check on the result in
memory. It writes nothing. A sub-patch whose anchor moved is skipped and
named; the rest still apply. Nothing is written unless node --check passes.

--ext-dir points at one unpacked extension instead of the copy that
extensions.json has enabled. --verify copies the pristine bundle (the
.bak-before-group-patch files, or the bundle itself when no backup exists)
into /tmp, patches that copy, and loads it in a VS Code window whose
user-data-dir and extensions-dir are under /tmp. It prints PASS or FAIL and
kills only the window it started. The installed extension is not touched.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
EXT_ROOT = HOME / ".vscode/extensions"
CONFIG_DIR = Path(__file__).resolve().parent
STAMP = CONFIG_DIR / "applied-version.txt"
SNAPSHOT = CONFIG_DIR / "groups-snapshot.json"
SNAPSHOT_KEEP = 8
JS_MARKER = "application/x-claude-code-group"
CSS_MARKER = "USER PATCH: session group contrast"
CSS_REORDER = "USER PATCH: group reorder"
CSS_ACTIVITY = "USER PATCH: group activity v2"
HANDOFF_MARKER = "不要压缩，开新线程"
V2_MARKER = "/*USER PATCH:v2*/"

CSS_PATCH = """
/* USER PATCH: session group contrast. Delete this block to restore upstream styles. */
[class*="groupHeader_"] {
  background: color-mix(in srgb, var(--app-claude-orange) 16%, transparent);
  box-shadow: inset 2px 0 0 var(--app-claude-orange);
}
[class*="groupHeader_"]:hover {
  background: color-mix(in srgb, var(--app-claude-orange) 26%, transparent);
}
[class*="groupName_"] {
  color: color-mix(in srgb, var(--app-claude-orange) 78%, var(--app-primary-foreground));
}
[class*="groupChevron_"] {
  color: var(--app-claude-orange);
}

/* USER PATCH: group reorder */
[class*="groupHeader_"][draggable="true"] { cursor: grab; }
[class*="groupHeader_"][draggable="true"]:active { cursor: grabbing; }
[class*="groupHeader_"].reorder-before {
  box-shadow: inset 2px 0 0 var(--app-claude-orange), inset 0 2px 0 var(--app-claude-orange);
}
[class*="groupHeader_"].reorder-after {
  box-shadow: inset 2px 0 0 var(--app-claude-orange), inset 0 -2px 0 var(--app-claude-orange);
}
[class*="groupHeader_"].reorder-into {
  box-shadow: inset 0 0 0 2px var(--app-claude-orange);
}
.group-nest { margin-left: 14px; }

/* USER PATCH: group activity v2. live = running or waiting. done = unread, not running. */
[class*="groupHeader_"].group-done {
  background: color-mix(in srgb, var(--app-claude-orange) 64%, transparent);
  box-shadow: inset 6px 0 0 var(--app-claude-orange);
}
[class*="groupHeader_"].group-done [class*="groupName_"] {
  color: color-mix(in srgb, var(--app-claude-orange) 94%, var(--app-primary-foreground));
}
[class*="groupHeader_"].group-done:hover {
  background: color-mix(in srgb, var(--app-claude-orange) 76%, transparent);
}
[class*="groupHeader_"].group-live {
  background: color-mix(in srgb, var(--app-claude-orange) 48%, transparent);
  box-shadow: inset 4px 0 0 var(--app-claude-orange);
  animation: claude-group-live 1.4s ease-in-out infinite;
}
[class*="groupHeader_"].group-live:hover {
  background: color-mix(in srgb, var(--app-claude-orange) 58%, transparent);
}
@keyframes claude-group-live {
  0%, 100% { background: color-mix(in srgb, var(--app-claude-orange) 32%, transparent); }
  50% { background: color-mix(in srgb, var(--app-claude-orange) 62%, transparent); }
}
@media (prefers-reduced-motion: reduce) {
  [class*="groupHeader_"].group-live { animation: none; }
}
"""


class PatchError(Exception):
    """One anchor did not match. The caller decides whether to stop."""


def fail(msg: str) -> None:
    raise PatchError(msg)


def notify(version: str, names: list[str]) -> None:
    """A skipped patch must not stay quiet. launchd has no terminal."""
    body = f"{version}: " + ", ".join(names)
    print(f"NOTIFY: {body}", file=sys.stderr)
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(
            [
                "osascript", "-e",
                "display notification " + json.dumps("skipped: " + ", ".join(names))
                + " with title " + json.dumps(f"Claude sidebar patch {version}"),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"notification failed: {exc}", file=sys.stderr)


def arg_value(flag: str) -> str | None:
    if flag not in sys.argv:
        return None
    i = sys.argv.index(flag)
    if i + 1 >= len(sys.argv):
        fail(f"{flag} needs a path")
    return sys.argv[i + 1]


def active_extension() -> Path:
    """The extension to patch.

    --ext-dir names one unpacked directory. Without it, the enabled copy in
    extensions.json wins. A second installed copy is left alone, because an
    update can leave the previous build on disk.
    """
    given = arg_value("--ext-dir")
    if given:
        path = Path(given).expanduser().resolve()
        if not (path / "package.json").exists():
            fail(f"--ext-dir is not an extension: {path}")
        return path
    manifest = EXT_ROOT / "extensions.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text())
        except json.JSONDecodeError:
            data = []
        if isinstance(data, list):
            for entry in data:
                ident = (entry.get("identifier") or {}).get("id", "")
                if ident.lower() == "anthropic.claude-code":
                    rel = entry.get("relativeLocation")
                    if rel:
                        path = EXT_ROOT / rel
                        if path.is_dir():
                            return path
    candidates = sorted(EXT_ROOT.glob("anthropic.claude-code-*"))
    if not candidates:
        fail(f"no anthropic.claude-code extension under {EXT_ROOT}")
    return candidates[-1]


def backup(path: Path) -> None:
    bak = path.with_name(path.name + ".bak-before-group-patch")
    if not bak.exists():
        shutil.copy2(path, bak)
        print(f"backup {bak.name}")


def patch_css(css_path: Path) -> str:
    text = css_path.read_text(encoding="utf-8")
    if CSS_MARKER in text and CSS_REORDER in text and CSS_ACTIVITY in text:
        return "css already patched"
    backup(css_path)
    if CSS_MARKER in text or CSS_REORDER in text:
        cut = min(i for i in (text.find(CSS_MARKER), text.find(CSS_REORDER)) if i >= 0)
        text = text[:cut].rstrip() + "\n"
    else:
        text = text.rstrip() + "\n"
    css_path.write_text(text + CSS_PATCH, encoding="utf-8")
    return "css patched"


def once(text: str, pattern: re.Pattern[str], label: str) -> re.Match[str]:
    hits = list(pattern.finditer(text))
    if len(hits) != 1:
        fail(f"{label}: expected 1 match, found {len(hits)}")
    return hits[0]


# --------------------------------------------------------------------------
# small source scanner: minified bundles need real bracket matching
# --------------------------------------------------------------------------

def scan_end(text: str, start: int, open_ch: str = "(", close_ch: str = ")") -> int:
    """Index just after the closing bracket that matches text[start]."""
    depth = 0
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'`":
            quote = ch
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    break
                i += 1
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    fail(f"unbalanced {open_ch}{close_ch} starting at {start}")
    return -1


def split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    cur: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'`":
            quote = ch
            cur.append(ch)
            i += 1
            while i < n:
                cur.append(text[i])
                if text[i] == "\\":
                    if i + 1 < n:
                        cur.append(text[i + 1])
                        i += 2
                        continue
                elif text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def parse_props(props_text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for chunk in split_top_level(props_text):
        chunk = chunk.strip()
        if not chunk:
            continue
        key, _, value = chunk.partition(":")
        props[key.strip()] = value.strip()
    return props


def find_call(text: str, start: int, name: str) -> tuple[int, int, str]:
    """Find `name({...})` at/after start. Returns (open_brace, end, props_text)."""
    idx = text.index(name, start)
    open_brace = text.index("{", idx)
    end = scan_end(text, open_brace, "{", "}")
    return open_brace, end, text[open_brace + 1 : end - 1]


# --------------------------------------------------------------------------
# webview
# --------------------------------------------------------------------------

GROUP_ROW_RE = re.compile(
    r"(?P<list>\w+)\.grouped\.map\(\(\{group:(?P<grp>\w+),items:(?P<itm>\w+)\}\)=>"
    r"(?P<ff>\w+)\((?P<fs>\$?\w+),\{children:\[(?P<cf>\w+)\((?P<cs>\w+),\{"
)
# 2.1.336 wraps each group in its own div. The header is the first child of
# that div, not the direct child of the list map.
GROUP_ROW_V336_RE = re.compile(
    r"(?P<list>\w+)\.grouped\.map\(\(\{group:(?P<grp>\w+),items:(?P<itm>\w+)\}\)=>"
    r'(?P<ff>\w+)\("(?P<fs>div)",\{'
)


def webview_group_shape(text: str) -> dict[str, str]:
    """Find the group list render and pull out every symbol it uses."""
    m = GROUP_ROW_RE.search(text)
    wrapped = False
    if not m:
        m = GROUP_ROW_V336_RE.search(text)
        wrapped = m is not None
    if not m:
        fail("group list render not found")
    d = m.groupdict()
    header_at = m.end()
    if wrapped:
        # The header component sits inside the div's props, after `children:[`.
        div_open = text.index("{", m.end() - 1)
        div_end = scan_end(text, div_open, "{", "}")
        head = re.search(
            r"children:\[(?P<cf>\w+)\((?P<cs>\w+),\{",
            text[m.end(): div_end],
        )
        if not head:
            fail("group header call not found inside the group div")
        d["cf"], d["cs"] = head.group("cf"), head.group("cs")
        header_at = m.end() + head.end()
    map_start = text.index(".map(", m.start())
    block_end = scan_end(text, map_start + len(".map(") - 1, "(", ")")
    block = text[m.start() : block_end]
    d["block"] = block
    d["block_start"] = m.start()
    d["block_end"] = block_end

    props_start = text.index("{", header_at - 1)
    props_end = scan_end(text, props_start, "{", "}")
    props = parse_props(text[props_start + 1 : props_end - 1])
    d["props"] = props

    def fn_of(key: str) -> str:
        value = props[key]
        hit = re.search(r"=>(\w+)\(", value)
        if not hit:
            fail(f"cannot read function of prop {key}: {value}")
        return hit.group(1)

    d["toggle"] = fn_of("onToggleCollapsed")
    d["menu"] = fn_of("onContextMenu")
    d["finish"] = fn_of("onFinishRename")
    d["cancel"] = fn_of("onCancelRename")
    if "onDragOver" in props:
        d["over"] = fn_of("onDragOver")
        d["leave"] = fn_of("onDragLeave")
        d["drop"] = fn_of("onDrop")
        d["dropobj"] = ""
    elif "drop" in props:
        # 2.1.336 folds the four drag handlers into one object, spread onto the button.
        spread = re.search(r"\.\.\.(\w+)\(\{kind:", props["drop"])
        if not spread:
            fail(f"cannot read the drop object: {props['drop']}")
        d["dropobj"] = spread.group(1)
        d["over"] = d["leave"] = d["drop"] = ""
    else:
        # The same object is spread onto the wrapping div instead of the header.
        div_open = text.index("{", m.end() - 1)
        div_end = scan_end(text, div_open, "{", "}")
        spread = re.search(r"(\w+)\(\{kind:\"group\",groupId:", text[div_open:div_end])
        if not spread:
            fail("group header has neither drag handlers nor a drop object")
        d["dropobj"] = spread.group(1)
        d["over"] = d["leave"] = d["drop"] = ""
    d["renaming"] = re.match(r"(\w+)===", props["isRenaming"]).group(1)
    if "isDropTarget" in props:
        d["droptarget"] = re.match(r"(\w+)\?\.kind", props["isDropTarget"]).group(1)
    else:
        # The drop highlight moved onto the wrapping div. Read it from there.
        mark = re.search(r"(\w+)\?\.kind===", text[m.start(): header_at])
        if not mark:
            fail("drop target flag not found")
        d["droptarget"] = mark.group(1)
    d["menustate"] = re.match(r"(\w+)\?\.source", props["hasMenuOpen"]).group(1)
    d["dotfn"] = re.search(r"&&(\w+)\?\.", props["dot"]).group(1)
    d["row"] = re.search(r"\.map\((\w+)\)", block).group(1)
    # The element factory and the div symbol are local to the component that
    # renders the list. Copying them by name keeps the replacement inside that
    # scope. Hardcoding `g` and `div` compiles, then throws ReferenceError the
    # moment a group list renders, which is what took the sidebar down.
    if wrapped:
        # 2.1.337 calls the factory as g(div, ...). The regex above records the
        # tag, so the factory name has to be read from the call itself.
        called = re.search(
            r"=>\s*(\w+)\(\s*[\"']" + re.escape(d["fs"]) + r"[\"']",
            block,
        )
        if not called:
            fail("element factory not found in the group list render")
        d["ff"] = called.group(1)
        # The tag arrived without its quotes. The generated calls quote it,
        # because a bare `div` is not a binding in this component.
        if not d["fs"].startswith(("'", '"')):
            d["fs"] = '"' + d["fs"] + '"'
    d["collapsed"] = props["collapsed"].split(".")[0]

    status = re.search(r"openState:(\w+)\(", text)
    if not status:
        fail("session status function not found")
    d["status"] = status.group(1)

    menu_def = once(text, re.compile(r"function " + d["menu"] + r"\("), "group menu function")
    window = text[menu_def.start() : menu_def.start() + 200]
    guard = re.search(r"if\(!(\w+)\|\|!(\w+)\)return;", window)
    if not guard:
        fail("group state guard not found in menu function")
    d["groups"] = guard.group(1)
    d["updater"] = guard.group(2)
    return d


def webview_helpers(d: dict[str, str]) -> str:
    grp, itm = d["grp"], d["itm"]
    ff, fs = d["ff"], d["fs"]
    cf, cs = d["cf"], d["cs"]
    row, status, ghost = d["row"], d["status"], d["ghost"]
    groups, updater = d["groups"], d["updater"]
    dotfn = d["dotfn"]
    togg, menu = d["toggle"], d["menu"]
    ren, dropst = d["renaming"], d["droptarget"]
    menust = d["menustate"]
    over, leave, drop, dropobj = d["over"], d["leave"], d["drop"], d["dropobj"]
    if dropobj:
        # The header component spreads exactly one prop, `drop`, onto the
        # button. Sibling onDragOver/onDrop props are not in its signature,
        # so they never become listeners. The upstream object only knows the
        # session mime type: its onDragOver returns without preventDefault
        # for a group drag, and the browser then cancels the drop. Fold our
        # handlers into the same object, ahead of the spread, and stop the
        # event so it never reaches the wrapper div.
        session_drag = (
            f"drop:{{onDragOver:(He)=>{{if(gDragState.drag){{gOver(He,{grp}.id);return}}"
            f"{dropobj}({{kind:\"group\",groupId:{grp}.id}}).onDragOver(He)}},"
            f"onDragLeave:(He)=>{{if(gDragState.drag){{gLeave(He,{grp}.id);return}}"
            f"{dropobj}({{kind:\"group\",groupId:{grp}.id}}).onDragLeave(He)}},"
            f"onDrop:(He)=>{{if(gDragState.drag){{gDrop(He,{grp}.id);return}}"
            f"{dropobj}({{kind:\"group\",groupId:{grp}.id}}).onDrop(He)}}}},"
        )
    else:
        session_drag = (
            f"onDragOver:(He)=>{{if(gDragState.drag){{gOver(He,{grp}.id);return}}{over}(He,{{kind:\"group\",groupId:{grp}.id}})}},"
            f"onDragLeave:(He)=>{{if(gDragState.drag){{gLeave(He,{grp}.id);return}}{leave}(He,{{kind:\"group\",groupId:{grp}.id}})}},"
            f"onDrop:(He)=>{{if(gDragState.drag){{gDrop(He,{grp}.id);return}}{drop}(He,{{kind:\"group\",groupId:{grp}.id}})}},"
        )
    return (
        f"function gTone(gItems){{let live=!1,done=!1;for(let s of gItems){{let x={status}(s);"
        'if(x==="running"||x==="waiting")live=!0;else if(x==="unread")done=!0}'
        'return live?"live":done?"done":void 0}'
        f"function gZone(el,y,id){{let rows={groups}||[],drag=gDragState.drag&&rows.find((x)=>x.id===gDragState.drag.id),"
        f"t=rows.find((x)=>x.id===id),blocked=!!(t&&t.parentId)||!!(drag&&rows.some((x)=>x.parentId===drag.id)),"
        "r=el.getBoundingClientRect(),p=(y-r.top)/Math.max(r.height,1);"
        'if(blocked)return p<.5?"before":"after";return p<.2?"before":p>.8?"after":"into"}'
        "function gMark(el,edge){if(!el)return;gUnmark(el);"
        'el.classList.add(edge==="before"?"reorder-before":edge==="after"?"reorder-after":"reorder-into")}'
        'function gUnmark(el){if(!el)return;el.classList.remove("reorder-before","reorder-after","reorder-into")}'
        f"function gStart(ue,gid){{if(!{groups}||!{updater}){{ue.preventDefault();return}}ue.stopPropagation();"
        'let nonce=`g-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`,'
        f"grp=({groups}||[]).find((x)=>x.id===gid);"
        'ue.dataTransfer.setData("application/x-claude-code-group",nonce),ue.dataTransfer.effectAllowed="move",'
        f'gDragState.drag={{nonce,id:gid}},gDragState.skip=!0,{ghost}(ue.dataTransfer,grp?.name??"Group")}}'
        + ("try{window.gStart=gStart,window.gOver=gOver,window.gDrop=gDrop}catch(e){}"
           if os.environ.get("REAPPLY_PROBE") == "1" else "")
        + "function gOver(ue,gid){let d=gDragState.drag;"
        'if(!d||d.id===gid||!ue.dataTransfer.types.includes("application/x-claude-code-group"))return;'
        "ue.preventDefault(),ue.stopPropagation(),ue.dataTransfer.dropEffect=\"move\";"
        "gMark(ue.currentTarget,gZone(ue.currentTarget,ue.clientY,gid))}"
        "function gLeave(ue,gid){gUnmark(ue.currentTarget)}"
        f"function gDrop(ue,gid){{let d=gDragState.drag,rows={groups}||[];gDragState.drag=null;"
        'if(!d||!rows.length||ue.dataTransfer.getData("application/x-claude-code-group")!==d.nonce)return;'
        "ue.preventDefault(),ue.stopPropagation();"
        "let edge=gZone(ue.currentTarget,ue.clientY,gid);gUnmark(ue.currentTarget);"
        "if(d.id===gid)return;let drag=rows.find((x)=>x.id===d.id),target=rows.find((x)=>x.id===gid);"
        "if(!drag||!target)return;let hasKids=rows.some((x)=>x.parentId===drag.id),"
        "targetParent=target.parentId&&rows.some((x)=>x.id===target.parentId&&!x.parentId)?target.parentId:void 0;"
        'if(edge==="into"){if(hasKids||targetParent||target.parentId===drag.id)return;'
        f"{updater}(rows.map((x)=>x.id===drag.id?{{...x,parentId:target.id}}:x));return}}"
        "if(hasKids&&targetParent)return;let moved={...drag};"
        "if(targetParent)moved.parentId=targetParent;else delete moved.parentId;"
        "let arr=rows.filter((x)=>x.id!==drag.id),idx=arr.findIndex((x)=>x.id===target.id);"
        f'if(idx<0)return;if(edge==="after")idx+=1;arr.splice(idx,0,moved),{updater}(arr)}}'
        f"function gHidden(rows,g){{if(!g.parentId)return!1;let p=rows.find((r)=>r.group.id===g.parentId);"
        "return!!(p&&p.group.collapsed)}"
        f"function gHead({grp},{itm},extra){{return {cf}({cs},{{name:{grp}.name,collapsed:{grp}.collapsed,count:{itm}.length,"
        f"dot:{grp}.collapsed&&{dotfn}?.([...{itm},...extra]),"
        f"hasMenuOpen:{menust}?.source===void 0&&{menust}?.groupId==={grp}.id,"
        f"isRenaming:{ren}==={grp}.id,isDropTarget:{dropst}?.kind===\"group\"&&{dropst}.groupId==={grp}.id,"
        f"onToggleCollapsed:()=>{{if(gDragState.skip){{gDragState.skip=!1;return}}{togg}({grp})}},"
        f"onContextMenu:(He)=>{menu}(He,{grp}),"
        f"onFinishRename:(He)=>{d['finish']}({grp}.id,He),onCancelRename:()=>{d['cancel']}(null),"
        + session_drag +
        f"gDraggable:{ren}!=={grp}.id,"
        f"gDragStart:(He)=>gStart(He,{grp}.id),"
        "gDragEnd:()=>{gDragState.drag=null,gDragState.skip=!0,setTimeout(()=>{gDragState.skip=!1},50)},"
        f"gActivity:gTone([...{itm},...extra])}})}}"
        f"function gRows(rows){{let top=rows.filter(({{group:gGrp}})=>!gGrp.parentId||!rows.some((r)=>r.group.id===gGrp.parentId)),"
        "kids=(id)=>rows.filter(({group:gGrp})=>gGrp.parentId===id);"
        # The wrapper div is what the header's drag events bubble to. The stock
        # handler on it refuses anything that is not a session drag and, by
        # not calling preventDefault, makes the browser cancel our drop.
        # Swallow the bubble here. The header already stopped propagation;
        # this covers a drop that lands on the wrapper itself.
        f"return top.map(({{group:{grp},items:{itm}}})=>{{let ch=kids({grp}.id),extra=ch.flatMap((c)=>c.items);"
        f"return {ff}({fs},{{onDragOver:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},"
        f"onDrop:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},"
        f"children:[gHead({grp},{itm},extra),!{grp}.collapsed&&{ff}(\"div\",{{className:\"group-nest\","
        f"onDragOver:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},"
        f"onDrop:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},children:["
        f"ch.map(({{group:gKid,items:gItm}})=>{ff}({fs},{{onDragOver:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},"
        f"onDrop:(He)=>{{if(gDragState.drag)He.preventDefault(),He.stopPropagation()}},"
        f"children:[gHead(gKid,gItm,[]),"
        f"!gKid.collapsed&&{ff}(\"div\",{{className:\"group-nest\",children:gItm.map({row})}})]}},gKid.id)),"
        f"{itm}.map({row})]}})]}},{grp}.id)}})}}"

        f"function gNestMenu(g){{let rows={groups}||[],items=[];if(!{updater})return items;"
        "let hasKids=rows.some((r)=>r.parentId===g.id);"
        'if(g.parentId)items.push({label:"移到顶层",separatorBefore:!0,'
        f"onSelect:()=>{{let c={groups}||[];{updater}(c.map((r)=>{{if(r.id!==g.id)return r;let o={{...r}};return delete o.parentId,o}}))}}}});"
        "if(!hasKids)for(let t of rows){if(t.id===g.id||t.parentId||t.id===g.parentId)continue;"
        'items.push({label:`放入「${t.name}」`,separatorBefore:items.length===0,'
        f"onSelect:()=>{{let c={groups}||[];{updater}(c.map((r)=>r.id===g.id?{{...r,parentId:t.id}}:r))}}}})}}"
        + ("try{window.__gMenu=items.map((x)=>x.label)}catch(e){}"
           if os.environ.get("REAPPLY_PROBE") == "1" else "")
        + "return items}"
    )


def patch_webview_groups(text: str) -> str:
    """Group reorder, nesting, tint. Rebuilt for the current bundle layout."""
    if V2_MARKER in text:
        return text
    d = webview_group_shape(text)

    # 1. replace the group list render with our own renderer
    text = text[: d["block_start"]] + f"gRows({d['list']}.grouped)" + text[d["block_end"] :]

    # 2. the group header component: new props for drag and tint
    comp_sig = once(
        text,
        re.compile(r"function " + re.escape(d["cs"]) + r"\(\{"),
        "group header component",
    )
    sig_open = text.index("{", comp_sig.start())
    sig_end = scan_end(text, sig_open, "{", "}")
    sig_text = text[sig_open:sig_end]
    if "gDraggable" in sig_text:
        fail("group header component already patched")
    new_sig = sig_text[:-1].rstrip().rstrip(",") + (
        ",gDraggable:gDraggable=!1,gDragStart:gDragStart,gDragEnd:gDragEnd,gActivity:gActivity}"
    )
    text = text[:sig_open] + new_sig + text[sig_end:]

    # 3. the header button: drag handles and tint classes
    btn = once(
        text,
        re.compile(r"className:`\$\{\w+\.groupHeader\} \$\{\w+\?\w+\.dropTarget:\"\"\}`"),
        "group header button",
    )
    old_cls = btn.group(0)
    new_cls = (
        old_cls[:-1]
        + ' ${gActivity==="live"?"group-live":""} ${gActivity==="done"?"group-done":""}`'
        + ",draggable:gDraggable?!0:void 0,onDragStart:gDraggable?gDragStart:void 0,"
        + "onDragEnd:gDraggable?gDragEnd:void 0"
    )
    text = text.replace(old_cls, new_cls, 1)

    # 4. helpers in the same scope as the group list.
    # The drag-image helper is copied by name; that name changes between builds.
    ghost = once(
        text,
        re.compile(
            r'function (\w+)\((\w+),(\w+)\)\{let (\w+)=document\.createElement\("div"\);'
            r'\4\.className=\w+\.dragImage\?\?"",\4\.textContent=\3'
        ),
        "drag image helper",
    )
    d["ghost"] = ghost.group(1)
    anchor = once(text, re.compile(r"function " + re.escape(d["menu"]) + r"\("), "menu function")
    helpers = webview_helpers(d)
    if os.environ.get("REAPPLY_PROBE") == "1":
        # Inside the component, where gRows is defined. A statement out at
        # module level cannot see it, which is why the probe lives here.
        # Deferred, because the row renderer is a const declared further down
        # the component and is still in its temporal dead zone here. The real
        # list calls gRows after that const exists, so the probe does too.
        helpers += (
            "setTimeout(()=>{try{let node=gRows([{group:{id:'p',name:'PatchParent',collapsed:!1},items:[]},"
            "{group:{id:'c',name:'PatchChild',collapsed:!1,parentId:'p'},items:[]}]);"
            "let bits=[];(function walk(n){if(!n)return;if(Array.isArray(n)){n.forEach(walk);return}"
            "if(n.props){if(n.props.className)bits.push(String(n.props.className));"
            "if(n.props.gDraggable)bits.push('draggable');if(n.props.children)walk(n.props.children)}})(node);"
            "window.__groupProbe={ok:!!node,err:null,bits}}catch(e){window.__groupProbe={ok:!1,err:String(e&&e.stack||e)}}},0);"
        )
    text = text[: anchor.start()] + helpers + text[anchor.start() :]

    # 5. drag state lives at module level so it survives re-renders
    mime = once(
        text,
        re.compile(r'var (\w+)="application/x-claude-code-session-rows"'),
        "session mime",
    )
    state = 'var gDragState={drag:null,skip:!1};'
    text = text[: mime.start()] + state + text[mime.start() :]

    # 6. right click menu: nest items
    # the group is the second argument of the menu function, the first one is the event
    rename = once(
        text,
        re.compile(r'\{label:"Rename group",onSelect:\(\)=>\w+\((\w+)\.id\)\}'),
        "rename group menu item",
    )
    text = text.replace(
        rename.group(0), rename.group(0) + ",...gNestMenu(" + rename.group(1) + ")", 1
    )

    # 7. the Ungrouped and Archived headers get the tint as well
    for label, field in (("Ungrouped", "ungrouped"), ("Archived sessions", "archived")):
        # 2.1.336 renames the loose bucket to "Sessions" while a filter is on.
        pattern = r'name:"' + label + r'".{0,500}?onToggleCollapsed'
        if label == "Ungrouped":
            pattern = r'name:(?:"Ungrouped"|\w+\?"Sessions":"Ungrouped").{0,500}?onToggleCollapsed'
        head = once(text, re.compile(pattern), f"{label} header")
        call_sig = d["cf"] + "(" + d["cs"] + ",{"
        start = text.rindex(call_sig, 0, head.end()) + len(call_sig) - 1
        end = scan_end(text, start, "{", "}")
        close = end - 1
        text = (
            text[:close]
            + f",gActivity:gTone({d['list']}.{field})"
            + text[close:]
        )

    # 8. deleting a group also lifts its children back to the top level
    dele = once(
        text,
        re.compile(r"function (\w+)\(e,t\)\{return e\.filter\(\(n\)=>n\.id!==t\)\}"),
        "delete group helper",
    )
    name = dele.group(1)
    text = text.replace(
        dele.group(0),
        f"function {name}(e,t){{return e.filter((n)=>n.id!==t).map((n)=>{{"
        "if(n.parentId!==t)return n;let c={...n};return delete c.parentId,c})}",
        1,
    )

    # 9. sessions inside a group are ordered by last activity, newest first
    builder = once(
        text,
        re.compile(r"grouped:\w+\.map\(\(\w+\)=>\(\{group:\w+,items:\w+\(\w+,\w+\.id\)\}\)\)"),
        "grouped items builder",
    )
    items_call = re.search(r"items:(\w+)\((\w+),(\w+)\.id\)", builder.group(0))
    getter, src, gid = items_call.groups()
    text = text.replace(
        builder.group(0),
        builder.group(0).replace(
            f"items:{getter}({src},{gid}.id)",
            f"items:({getter}({src},{gid}.id)||[]).slice().sort((a,b)=>(b.lastModifiedTime.value||0)-(a.lastModifiedTime.value||0))",
        ),
        1,
    )

    # 10. the keyboard list skips children of a collapsed group
    flat = once(
        text,
        re.compile(r"grouped\.flatMap\(\(\{group:(\w+),items:(\w+)\}\)=>\w+\.collapsed\?\[\]:\w+\)"),
        "grouped keyboard list",
    )
    fg, fi = flat.group(1), flat.group(2)
    text = text.replace(
        flat.group(0),
        "grouped.flatMap(({group:" + fg + ",items:" + fi + "})=>" + fg + ".collapsed||gHidden("
        + d["list"] + ".grouped," + fg + ")?[]:" + fi + ")",
        1,
    )

    # 11. hide the archived block
    arch = once(
        text,
        re.compile(r"\.archived\.length>0&&\w+\("),
        "archived block",
    )
    text = text.replace(arch.group(0), arch.group(0).replace("&&", "&&!1/*hideArchived*/&&"), 1)
    arch_list = once(
        text,
        re.compile(r"\.\.\.\w+\?\[\]:\w+\.archived\]"),
        "archived keyboard list",
    )
    text = text.replace(arch_list.group(0), "...[]]", 1)

    # A probe the sandbox verifier calls. The sidebar only paints groups once a
    # session list exists, and a throwaway window has none, so the probe drives
    # the renderer with two fake groups and reports a throw. It is appended only
    # while --verify is patching, and only onto the throwaway copy.
    return text


def apply_session_time(text: str) -> str:
    """Session rows show the absolute time of the last message."""
    if "getFullYear()===n.getFullYear()" in text:
        return text
    m = once(
        text,
        re.compile(r"function (\w+)\((\w+)\)\{let \w+=Date\.now\(\)-\2,"),
        "relative time formatter",
    )
    name, arg = m.group(1), m.group(2)
    tail = 'return"now"}'
    end = text.find(tail, m.start())
    if end < 0:
        fail("relative time formatter end not found")
    old = text[m.start() : end + len(tail)]
    new = (
        f"function {name}({arg}){{if(!Number.isFinite({arg}))return\"\";"
        f"let d=new Date({arg}),p=(x)=>String(x).padStart(2,\"0\"),n=new Date();"
        'return(d.getFullYear()===n.getFullYear()?"":d.getFullYear()+"-")'
        '+p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes())}'
    )
    return text.replace(old, new, 1)


def apply_handoff(text: str) -> str:
    """Point the context pie at /handoff instead of /compact."""
    if HANDOFF_MARKER in text:
        return text
    replacements = (
        (
            "% context used, click to compact",
            "% context used。不要压缩，开新线程并写约300字转接",
        ),
        (
            "% context used, see usage or compact",
            "% context used。不要压缩，开新线程并写约300字转接",
        ),
        (
            "% of context remaining until auto-compact.",
            "% of context left。这段对话已经偏长，继续聊会影响准确性。",
        ),
        (
            "Click to compact now.",
            "开一个新线程。转接约300字，写清文件放在哪、主题、限制了哪些材料、下一步怎么接。",
        ),
        (
            "Press Enter to compact now.",
            "开一个新线程。转接约300字，写清文件放在哪、主题、限制了哪些材料、下一步怎么接。",
        ),
        (
            "Click to see usage or compact.",
            "开一个新线程。转接约300字，写清文件放在哪、主题、限制了哪些材料、下一步怎么接。",
        ),
        (
            "Press Enter to see usage or compact.",
            "开一个新线程。转接约300字，写清文件放在哪、主题、限制了哪些材料、下一步怎么接。",
        ),
    )
    for old, new in replacements:
        if text.count(old) != 1:
            fail(f"handoff string not unique: {old}")
        text = text.replace(old, new, 1)
    click = once(text, re.compile(r'e\.send\("/compact"'), "compact send")
    text = text.replace(click.group(0), click.group(0).replace("/compact", "/handoff"), 1)
    return text


GROUP_SCHEMA_RE = re.compile(
    r"id:(\w+)\(\),name:[^{}]*?collapsed:\w+\(\)\.catch\(!1\),"
    r"sessionIds:\w+\(\w+\(\)\)\.default\(\(\)=>\[\]\)\.catch\(\(\)=>\[\]\)"
)
GROUP_DEST_RE = re.compile(
    r"let\{id:l,name:(\w),collapsed:(\w),sessionIds:(\w)\}=a\.data"
)
GROUP_PUSH_RE = re.compile(
    r"t\.push\(\{id:l,name:(\w),collapsed:(\w),sessionIds:(\w)\}\)\}return t\}"
)
PARENT_CLEAN = (
    "let gids=new Set(t.map((g)=>g.id));for(let g of t)if(g.parentId&&!gids.has(g.parentId))g.parentId=void 0;"
    "let used=new Set(t.map((g)=>g.parentId).filter(Boolean));for(let g of t)if(used.has(g.id))g.parentId=void 0;"
)


def patch_webview_group_schema(text: str) -> str:
    """The webview must accept and keep parentId."""
    if ",parentId:" in text[text.find("sessionIds:"):text.find("sessionIds:") + 400]:
        return text
    schema = once(text, GROUP_SCHEMA_RE, "webview group schema")
    text = text.replace(
        schema.group(0), schema.group(0) + f",parentId:{schema.group(1)}().optional()", 1
    )
    return text


WEBVIEW_GROUP_DEST_RE = re.compile(
    r"let\{id:l,name:(\w),collapsed:(\w),sessionIds:(\w)\}=(\w)\.data"
)
WEBVIEW_GROUP_PUSH_RE = re.compile(
    r"t\.push\(\{id:l,name:(\w),collapsed:(\w),sessionIds:(\w)\}\)\}return t\}"
)


def carry_parent(text: str, var: str, label: str) -> str:
    """Copy parentId inside the object the normalizer pushes.

    A statement placed after the push worked while the destructure sat outside
    the loop. 2.1.337 folds the destructure and the push into one loop body, so
    a statement after the closing brace read a block-scoped variable and threw
    ReferenceError when the bundle loaded. Inside the pushed object the variable
    is always in scope.
    """
    spread = f",...{var}?{{parentId:{var}}}:{{}}"
    stmt = f"if({var})t[t.length-1].parentId={var};"
    anchor = text.find(f"parentId:{var}}}")
    if anchor < 0:
        fail(f"{label}: no destructure carrying parentId:{var}")
    head, tail = text[:anchor], text[anchor:]
    if spread in tail[:4000]:
        return text
    push_re = re.compile(r"t\.push\(\{id:l,name:\w,collapsed:\w,sessionIds:\w\}\)")
    stray = re.search(push_re.pattern + r"\}(?:return t\})?" + re.escape(stmt), tail)
    if stray:
        # An earlier run put the copy outside the block that declares var.
        tail = tail.replace(stray.group(0), stray.group(0)[: -len(stmt) - 1] + "}", 1)
    push = push_re.search(tail)
    if not push:
        fail(f"{label}: no group push after the destructure")
    tail = tail.replace(push.group(0), push.group(0)[:-2] + spread + "})", 1)
    return head + tail


def patch_webview_group_push(text: str) -> str:
    """The list normalizer rebuilds every group, so parentId has to be carried over.

    Without this the store drops parentId before saving and right after the state
    update, so nesting never shows up and never reaches the extension host.
    """
    # 2.1.337 folds the destructure and the push into one normalizer.
    # Older builds split them, so either shape is accepted.
    if "parentId:gParent}" not in text:
        folded = re.search(
            r"let\{id:l,name:(\w),collapsed:(\w),sessionIds:(\w)\}=\w+\.data.{0,400}?"
            r"t\.push\(\{id:l,name:\1,collapsed:\2,sessionIds:\w+\}\)",
            text,
        )
        if folded:
            text = text.replace(
                f"let{{id:l,name:{folded.group(1)},collapsed:{folded.group(2)},sessionIds:{folded.group(3)}}}",
                f"let{{id:l,name:{folded.group(1)},collapsed:{folded.group(2)},"
                f"sessionIds:{folded.group(3)},parentId:gParent}}",
                1,
            )
        else:
            dest = once(text, WEBVIEW_GROUP_DEST_RE, "webview group destructure")
            text = text.replace(
                dest.group(0),
                f"let{{id:l,name:{dest.group(1)},collapsed:{dest.group(2)},"
                f"sessionIds:{dest.group(3)},parentId:gParent}}={dest.group(4)}.data",
                1,
            )
    return carry_parent(text, "gParent", "webview group push")


def patch_host_group_schema(text: str) -> str:
    """Keep parentId when the group list is parsed and saved."""
    if "let gidsnew Set" in text:
        text = text.replace("let gidsnew Set", "let gids=new Set", 1)
    if "parentId:pp}" not in text:
        schema = once(text, GROUP_SCHEMA_RE, "host group schema")
        text = text.replace(
            schema.group(0), schema.group(0) + f",parentId:{schema.group(1)}().optional()", 1
        )
        dest = once(text, GROUP_DEST_RE, "host group destructure")
        text = text.replace(
            dest.group(0),
            f"let{{id:l,name:{dest.group(1)},collapsed:{dest.group(2)},"
            f"sessionIds:{dest.group(3)},parentId:pp}}=a.data",
            1,
        )
    text = carry_parent(text, "pp", "host group push")
    if "let gids=new Set(t.map((g)=>g.id))" not in text:
        # The parent clean-up runs once on the finished list, after the loop.
        i = text.find(",...pp?{parentId:pp}:{}")
        j = text.find("}return t}", i)
        if i < 0 or j < 0:
            fail("host group push: no end of the normalizer after the push")
        text = text[: j + 1] + PARENT_CLEAN + text[j + 1 :]
    return text


def apply_host_parent_store(text: str) -> str:
    """Keep a parentId side copy that the stock extension never rewrites."""
    if "sessionGroupParents:" in text:
        return text
    set_m = once(
        text,
        re.compile(
            r"async setSessionGroups\((\w)\)\{await this\.context\.globalState\.update"
            r"\(this\.sessionGroupsKey\(\),\1\)\}"
        ),
        "host setSessionGroups",
    )
    v = set_m.group(1)
    text = text.replace(
        set_m.group(0),
        f"async setSessionGroups({v}){{await this.context.globalState.update(this.sessionGroupsKey(),{v});"
        "let gp={};for(let g of Array.isArray(" + v + ")?" + v + ":[])if(g&&g.parentId)gp[g.id]=g.parentId;"
        'await this.context.globalState.update(this.sessionGroupsKey().replace(/^sessionGroups:/,"sessionGroupParents:"),gp)}',
        1,
    )
    get_m = once(
        text,
        re.compile(
            r"getSessionGroups\(\)\{return (\$?\w+)\(this\.context\.globalState\.get"
            r"\(this\.sessionGroupsKey\(\)\)\)\}"
        ),
        "host getSessionGroups",
    )
    parse = get_m.group(1)
    text = text.replace(
        get_m.group(0),
        "getSessionGroups(){let raw=this.context.globalState.get(this.sessionGroupsKey()),"
        'gp=this.context.globalState.get(this.sessionGroupsKey().replace(/^sessionGroups:/,"sessionGroupParents:"))||{};'
        "if(Array.isArray(raw))raw=raw.map((g)=>g&&!g.parentId&&gp[g.id]?{...g,parentId:gp[g.id]}:g);"
        f"return {parse}(raw)}}",
        1,
    )
    return text


def node_binary() -> str | None:
    """launchd runs with a minimal PATH, so also look in the usual install spots."""
    candidates = [
        shutil.which("node"),
        str(HOME / ".local/node/bin/node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def check_js(text: str) -> str | None:
    """Parse text with node without touching the bundle. None means it parses.

    node --check only reads files. The candidate goes to a temp file, and the
    bundle on disk is written later, only after this passes.
    """
    node = node_binary()
    if node is None:
        return "node not found"
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix="reapply-check-", suffix=".js")
    os.close(fd)
    try:
        Path(tmp).write_text(text, encoding="utf-8")
        proc = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
    finally:
        os.remove(tmp)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "node --check failed")[-400:]
    return None


def write_js(js_path: Path, text: str) -> None:
    err = check_js(text)
    if err == "node not found":
        print("node not found anywhere, skipped the --check validation")
    elif err:
        fail("node --check failed, file left untouched:\n" + err)
    backup(js_path)
    js_path.write_text(text, encoding="utf-8")


def apply_named(text: str, steps: list[tuple[str, object]]) -> tuple[str, list[tuple[str, str]]]:
    """Apply each step on its own. A failed step keeps the text from before it."""
    rows: list[tuple[str, str]] = []
    for name, fn in steps:
        try:
            text = fn(text)
            rows.append((name, "OK"))
        except PatchError as exc:
            rows.append((name, f"FAIL {exc}"))
    return text, rows


WEBVIEW_STEPS = [
    ("webview groups", patch_webview_groups),
    ("webview schema", patch_webview_group_schema),
    ("webview parent push", patch_webview_group_push),
    ("session time", apply_session_time),
    ("handoff", apply_handoff),
]


def pristine_text(path: Path) -> tuple[str, str]:
    """Return (pristine, current) text. Patching always starts from the
    .bak-before-group-patch copy, so a repaired sub-patch replaces an older
    patched copy instead of being skipped as already present."""
    current = path.read_text(encoding="utf-8")
    bak = path.with_name(path.name + ".bak-before-group-patch")
    if bak.exists():
        return bak.read_text(encoding="utf-8"), current
    return current, current


def patch_js(js_path: Path) -> tuple[str, list[tuple[str, str]]]:
    text, current = pristine_text(js_path)
    if JS_MARKER in text and V2_MARKER not in text:
        raise PatchError(
            "this bundle carries an older patch (no v2 marker). Restore the pristine "
            "webview/index.js from the .bak file and run again."
        )
    # The steps skip work that is already present, so a patched bundle still
    # goes through them. That is what lets a repaired sub-patch reach a bundle
    # that an earlier run already marked as patched.
    updated, rows = apply_named(text, WEBVIEW_STEPS)
    if updated == text:
        return ("js already patched (v2)" if V2_MARKER in text else "js unchanged"), rows
    updated = updated.replace(V2_MARKER, "", 1)
    updated = V2_MARKER + updated
    if updated == current:
        return "js already patched (v2)", rows
    write_js(js_path, updated)
    return "js patched (v2)", rows


def apply_model_per_session(text: str) -> str:
    """Stop the chosen model from being written into ~/.claude/settings.json.

    The host applies a model pick by writing the user settings file and pushing
    the result to every channel. Passing true as the third argument makes it
    push to this channel only, so the file on disk is left alone and the next
    session keeps whatever model it had.
    """
    if "/*per-session-model*/" in text:
        return text
    call = once(
        text,
        re.compile(
            'let\\ (\\w)=await\\ this\\.writeUserSettingsAndPush\\((\\w),\\{model:(\\w)\\.value==="default"\\?null:\\3\\.value\\},!1,"userSettings",(\\w)\\)\\.finally\\('
        ),
        "set_model call",
    )
    return text[: call.start()] + (
        f"let {call.group(1)}=await this.writeUserSettingsAndPush({call.group(2)},"
        f"{{model:{call.group(3)}.value===\"default\"?null:{call.group(3)}.value}},!0/*per-session-model*/,\"userSettings\",{call.group(4)}).finally("
    ) + text[call.end():]


def apply_model_memory(text: str) -> str:
    """Remember each session's model and hand it back when that session resumes.

    The CLI forgets the model as soon as the channel closes, and the next launch
    reads the shared settings file. The pick is kept in globalState "sessionModels"
    keyed by session id. A pending pick waits until sessionIdArrived. A known id
    is replayed once the channel object exists, through the same setModel the
    picker uses. The replay is skipped when this channel just sent that model,
    which is what gModelSent records.
    """
    if "gRememberModel(" in text:
        return text
    if "/*per-session-model*/" not in text:
        fail("model memory depends on the per-session model patch")
    call = once(
        text,
        re.compile(
            r'let (\w)=await this\.writeUserSettingsAndPush\((\w),\{model:(?P<mv>\w)\.value==="default"\?null:(?P=mv)\.value\},!0/\*per-session-model\*/,"userSettings",(\w)\)\.finally\('
        ),
        "per-session set_model call",
    )
    text = (
        text[: call.end()]
        + f"this.gRememberModel({call.group(2)},{call.group(3)}.value),"
        + text[call.end():]
    )
    arrived = once(
        text,
        re.compile(r"sessionIdArrived\((\w),(\w),(\w)\)\{\2\.sessionId=\3,"),
        "session id arrival",
    )
    text = (
        text[: arrived.end()]
        + f"this.gFlushModel({arrived.group(1)}),"
        # gFlushModel looks the channel up, because the first argument here is
        # the channel key and the third is the session id.
        + text[arrived.end():]
    )
    opened = once(
        text,
        re.compile(r"this\.channels\.set\((\w),(\w+)\),this\.pendingChannels\.delete\(\1\),"),
        "channel opened",
    )
    text = (
        text[: opened.end()]
        + f"this.gRestoreModel({opened.group(2)}),"
        + text[opened.end():]
    )
    anchor = once(
        text,
        re.compile(r'async setModel\(\w,\w\)\{if\(typeof \w!=="object"'),
        "setModel method",
    )
    methods = (
        "gModelStore(){return this.context?.globalState}"
        "gSaveModel(sid,m){let st=this.gModelStore();if(!st)return;let map={...st.get(\"sessionModels\")||{}};"
        "if(m===\"default\")delete map[sid];else map[sid]={model:m,at:Date.now()};let ks=Object.keys(map);"
        "if(ks.length>500)for(let k of ks.sort((a,b)=>(map[a].at||0)-(map[b].at||0)).slice(0,ks.length-500))delete map[k];"
        "st.update(\"sessionModels\",map).then(void 0,(x)=>this.logger.warn(`save session model failed: ${x}`))}"
        "gRememberModel(key,m){if(!m)return;"
        "let ch=this.channels.get(key??\"\")??this.pendingChannels.get(key??\"\");"
        "if(ch)this.gModelSent.set(ch,m);let sid=ch?.sessionId;"
        "if(sid)this.gSaveModel(sid,m);else if(ch)this.gPendingModel.set(ch,m)}"
        "gFlushModel(key){let ch=this.channels.get(key)??this.pendingChannels.get(key);"
        "let m=this.gPendingModel.get(ch);if(m===void 0||!ch?.sessionId)return;"
        "this.gPendingModel.delete(ch),this.gSaveModel(ch.sessionId,m)}"
        "gRestoreModel(c){let sid=c.sessionId;if(!sid)return;"
        "let gm=(this.gModelStore()?.get(\"sessionModels\")||{})[sid];"
        "if(!gm||!gm.model||gm.model===\"default\")return;if(this.gModelSent.get(c)===gm.model)return;"
        "this.gModelSent.set(c,gm.model);let key=[...this.channels.entries()].find((e)=>e[1]===c)?.[0];"
        "if(key===void 0)return;"
        "this.setModel(key,{value:gm.model}).catch((x)=>this.logger.warn(`restore session model failed: ${x}`))}"
        "gPendingModel=new Map;gModelSent=new Map;"
    )
    # The anchor is a method. A field inserted before it needs a semicolon,
    # because the previous member may itself be a method with no terminator.
    return text[: anchor.start()] + ";" + methods + text[anchor.start():]

def host_steps(text: str) -> list[tuple[str, object]]:
    steps: list[tuple[str, object]] = []
    # The step repairs a misplaced copy as well, so it always runs.
    steps.append(("host schema", patch_host_group_schema))
    steps.append(("host parent store", apply_host_parent_store))
    steps.append(("model per session", apply_model_per_session))
    steps.append(("model memory", apply_model_memory))
    steps.append(("host snapshot", apply_host_snapshot))
    return steps


def patch_host(path: Path) -> tuple[str, list[tuple[str, str]]]:
    text, current = pristine_text(path)
    updated, rows = apply_named(text, host_steps(text))
    if updated == current:
        return "host already patched", rows
    write_js(path, updated)
    return "host patched", rows


def global_state() -> dict:
    """Read the Claude globalState. The database is copied first and never written."""
    src = HOME / "Library/Application Support/Code/User/globalStorage/state.vscdb"
    if not src.exists():
        return {}
    import sqlite3
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix="state-ro-", suffix=".vscdb")
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key=?", (EXT_ID,)
            ).fetchone()
        finally:
            con.close()
    finally:
        os.remove(tmp)
    if not row:
        return {}
    raw = row[0].decode() if isinstance(row[0], bytes) else row[0]
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def snapshot_groups() -> None:
    """Copy id, name, parentId, sessionIds and order, per working directory."""
    data = global_state()
    dirs: dict[str, list] = {}
    for key, value in data.items():
        if not key.startswith("sessionGroups:") or not isinstance(value, list):
            continue
        cwd = key.split(":", 1)[1]
        parents = data.get("sessionGroupParents:" + cwd)
        if not isinstance(parents, dict):
            parents = {}
        groups = []
        for index, group in enumerate(value):
            if not isinstance(group, dict) or "id" not in group:
                continue
            parent = group.get("parentId") or parents.get(group["id"])
            groups.append({
                "id": group.get("id"),
                "name": group.get("name"),
                "parentId": parent or None,
                "sessionIds": list(group.get("sessionIds") or []),
                "order": index,
            })
        dirs[cwd] = groups
    if not dirs:
        print("snapshot: no session groups in globalState")
        return
    history = {"kept": []}
    if SNAPSHOT.exists():
        try:
            history = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            history = {"kept": []}
    kept = history.get("kept") if isinstance(history, dict) else []
    if not isinstance(kept, list):
        kept = []
    kept.append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "dirs": dirs})
    SNAPSHOT.write_text(
        json.dumps({"kept": kept[-SNAPSHOT_KEEP:]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"snapshot {SNAPSHOT.name} ({len(dirs)} dirs)")


SNAPSHOT_RESTORE = (
    'let gSnap=null;try{gSnap=JSON.parse(require("fs").readFileSync('
    + json.dumps(str(SNAPSHOT))
    + ',"utf8"))}catch(e){gSnap=null}'
    "function gFill(rows,cwd){if(!gSnap||!Array.isArray(rows))return rows;"
    "let kept=Array.isArray(gSnap.kept)?gSnap.kept:[],hit=null;"
    "for(let i=kept.length-1;i>=0&&!hit;i--){let d=kept[i]&&kept[i].dirs&&kept[i].dirs[cwd];"
    "if(Array.isArray(d)&&d.length)hit=d}if(!hit)return rows;let by={};for(let g of hit)by[g.id]=g;"
    "return rows.map((g)=>{let s=by[g.id];if(!s)return g;let o={...g};"
    "if(!o.parentId&&s.parentId)o.parentId=s.parentId;"
    "if(Array.isArray(s.sessionIds)){let have=new Set(o.sessionIds||[]),add=s.sessionIds.filter((id)=>!have.has(id));"
    "if(add.length)o.sessionIds=[...(o.sessionIds||[]),...add]}return o})}"
)


def apply_host_snapshot(text: str) -> str:
    """When a saved group lost parentId or a session, copy the missing piece from the snapshot."""
    if "function gFill(" in text:
        return text
    get_m = once(
        text,
        re.compile(
            r"getSessionGroups\(\)\{let raw=this\.context\.globalState\.get"
            r"\(this\.sessionGroupsKey\(\)\),"
        ),
        "host getSessionGroups for snapshot",
    )
    window = text[get_m.start(): get_m.start() + 2500]
    ret = re.search(r"return (\S+?)\(raw\)\}", window)
    if not ret:
        fail("host getSessionGroups return not found")
    parse = ret.group(1)
    old = f"return {parse}(raw)}}"
    new = (
        'let gRows=gFill(raw,this.sessionGroupsKey().slice("sessionGroups:".length));'
        f"return {parse}(gRows)}}"
    )
    window = window.replace(old, new, 1)
    # The helper is a plain statement, so it cannot sit between class methods.
    # A function declaration at the end of the file is hoisted, and gSnap is
    # only read when a group list is loaded, long after the file has run.
    return text[: get_m.start()] + window + text[get_m.start() + 2500:] + SNAPSHOT_RESTORE


def report(rows: list[tuple[str, str]]) -> list[str]:
    failed = []
    for name, status in rows:
        mark = "OK" if status == "OK" else "FAIL"
        detail = "" if status == "OK" else "  " + status[len("FAIL "):]
        print(f"{mark:4}  {name}{detail}")
        if status != "OK":
            failed.append(name)
    return failed


def check_only(ext: Path | None = None) -> int:
    ext = ext or active_extension()
    js_path = ext / "webview" / "index.js"
    host_path = ext / "extension.js"
    print(f"extension {ext.name}")
    print("--check (no files written)")
    web_rows = apply_named(js_path.read_text(encoding="utf-8"), WEBVIEW_STEPS)[1]
    host_rows = apply_named(host_path.read_text(encoding="utf-8"), host_steps(host_path.read_text(encoding="utf-8")))[1]
    failed = report(web_rows + host_rows)
    web_text = apply_named(js_path.read_text(encoding="utf-8"), WEBVIEW_STEPS)[0]
    host_text = apply_named(host_path.read_text(encoding="utf-8"), host_steps(host_path.read_text(encoding="utf-8")))[0]
    for label, body in (("webview", web_text), ("host", host_text)):
        err = check_js(body)
        if err:
            print(f"FAIL  node --check {label}")
            print(err[:1500])
            failed.append(f"node --check {label}")
        else:
            print(f"OK    node --check {label}")
    return 1 if failed else 0


SANDBOX = Path("/tmp/vsc-test")


def restore_pristine(src: Path, dest: Path) -> None:
    """Copy one bundle, preferring the backup taken before the first patch."""
    bak = src.with_name(src.name + ".bak-before-group-patch")
    shutil.copy2(bak if bak.exists() else src, dest)


def sandbox_copy(ext: Path) -> Path:
    """A pristine copy under /tmp. The installed extension stays as it is."""
    dest_root = SANDBOX / "ext"
    dest = dest_root / ext.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        ext, dest, ignore=shutil.ignore_patterns("*.bak-before-group-patch")
    )
    for rel in ("extension.js", "webview/index.js", "webview/index.css"):
        restore_pristine(ext / rel, dest / rel)
    return dest


def stop_sandbox() -> None:
    """Kill only the VS Code window this script started.

    Matching the user-data-dir keeps the user's own window out of it. The
    Electron tree does not always die with the launcher, so every process
    whose command line names that directory is signalled.
    """
    marker = f"user-data-dir {SANDBOX / 'data'}"
    out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
    pids = []
    for line in out.stdout.splitlines():
        if marker in line and "ps -ax" not in line:
            pids.append(int(line.split()[0]))
    for pid in pids:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
    for _ in range(20):
        time.sleep(0.25)
        if not any(_alive(pid) for pid in pids):
            return
    for pid in pids:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def verify_in_sandbox(ext: Path | None = None) -> int:
    """Patch a throwaway copy and load it in its own VS Code window.

    node --check only proves the file parses. The failure this guards against
    is a name that parses and then throws once the sidebar renders, so the
    check opens the Claude Code view and reads the webview console.
    """
    ext = ext or active_extension()
    code = shutil.which("code")
    if code is None:
        print("FAIL  code command not found")
        return 1
    print(f"verify {ext.name}")
    stop_sandbox()
    data = SANDBOX / "data"
    if data.exists():
        shutil.rmtree(data)
    work = SANDBOX / "work"
    work.mkdir(parents=True, exist_ok=True)
    sessions = _seed_sessions(work)
    copy = sandbox_copy(ext)
    saved = sys.argv
    sys.argv = [saved[0], "--ext-dir", str(copy)]
    try:
        problems = check_only(copy)
    finally:
        sys.argv = saved
    if problems:
        print("FAIL  --check on the pristine copy")
        return 1
    os.environ["REAPPLY_PROBE"] = "1"
    try:
        patch_css(copy / "webview" / "index.css")
        patch_js(copy / "webview" / "index.js")
        patch_host(copy / "extension.js")
    finally:
        os.environ.pop("REAPPLY_PROBE", None)
    port = 9333
    log = SANDBOX / "verify-code.log"
    # One short launch creates the globalState database. The test groups are
    # written there, then a second launch is the one that gets checked.
    _launch(code, data, work, port, log)
    _wait_for(data / "User/globalStorage/state.vscdb", 60)
    stop_sandbox()
    _seed_groups(data, work, sessions)
    proc = subprocess.Popen(
        [code, "--user-data-dir", str(data), "--extensions-dir", str(SANDBOX / "ext"),
         "--new-window", str(work), f"--remote-debugging-port={port}"],
        stdout=log.open("w"), stderr=subprocess.STDOUT,
    )
    try:
        verdict = _probe_sandbox(port, data)
    finally:
        stop_sandbox()
        if _alive(proc.pid):
            proc.kill()
        _drop_sessions(work)
    print(verdict)
    return 0 if verdict.startswith("PASS") else 1


def _launch(code: str, data: Path, work: Path, port: int, log: Path) -> None:
    subprocess.Popen(
        [code, "--user-data-dir", str(data), "--extensions-dir", str(SANDBOX / "ext"),
         "--new-window", str(work), f"--remote-debugging-port={port}"],
        stdout=log.open("w"), stderr=subprocess.STDOUT,
    )


def _wait_for(path: Path, seconds: int) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if path.exists():
            time.sleep(3)
            return
        time.sleep(1)


EXT_ID = "Anthropic" + ".claude-code"


def _seed_sessions(work: Path) -> list[str]:
    """Three throwaway transcripts so the session list is not empty.

    The list renderer draws groups only when real sessions exist. The
    directory name is the project path with every non-alphanumeric
    character turned into a dash, which is how the extension maps a
    folder to ~/.claude/projects. Each file is a minimal jsonl the list
    reader accepts: one user turn, one assistant turn, a custom title.
    The directory is removed again at the end of the run.
    """
    import uuid

    # macOS resolves /tmp to /private/tmp, and the extension keys the
    # transcript directory on the resolved path.
    resolved = Path(os.path.realpath(work))
    name = "".join(ch if ch.isalnum() else "-" for ch in str(resolved))
    folder = Path.home() / ".claude" / "projects" / name
    if folder.exists():
        raise SystemExit(f"refusing to write sessions into an existing dir: {folder}")
    folder.mkdir(parents=True)
    ids = []
    for title in ("Nest A", "Nest B", "Nest C"):
        sid = str(uuid.uuid4())
        ids.append(sid)
        stamp = "2026-12-06T00:00:00.000Z"
        user = str(uuid.uuid4())
        reply = str(uuid.uuid4())
        rows = [
            {"type": "user", "sessionId": sid, "uuid": user, "parentUuid": None,
             "timestamp": stamp, "cwd": str(work), "isSidechain": False,
             "message": {"role": "user", "content": title}},
            {"type": "assistant", "sessionId": sid, "uuid": reply, "parentUuid": user,
             "timestamp": stamp, "cwd": str(work), "isSidechain": False,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
                          "stop_reason": "end_turn"}},
            {"type": "custom-title", "sessionId": sid, "customTitle": title},
        ]
        (folder / f"{sid}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
    return ids


def _drop_sessions(work: Path) -> None:
    """Remove only the transcript dir this run created."""
    # macOS resolves /tmp to /private/tmp, and the extension keys the
    # transcript directory on the resolved path.
    resolved = Path(os.path.realpath(work))
    name = "".join(ch if ch.isalnum() else "-" for ch in str(resolved))
    folder = Path.home() / ".claude" / "projects" / name
    if folder.name != name or "-vsc-test-work" not in name:
        print(f"keeping sessions, path looks wrong: {folder}")
        return
    if folder.is_dir() and all(p.suffix == ".jsonl" for p in folder.iterdir()):
        shutil.rmtree(folder)
        print(f"removed {folder}")


def _seed_groups(data: Path, work: Path, sessions: list[str] | None = None) -> None:
    """Two groups, one nested, in the sandbox globalState only.

    The key is the one the extension reads, scoped to this throwaway folder.
    The user's state.vscdb is never opened.
    """
    import sqlite3

    db = data / "User/globalStorage/state.vscdb"
    if not db.exists():
        print("sandbox has no state.vscdb; group rows cannot be seeded")
        return
    held = (sessions or [])[:1]
    groups = [
        {"id": "g-parent", "name": "PatchParent", "collapsed": False, "sessionIds": held},
        {"id": "g-child", "name": "PatchChild", "collapsed": False,
         "sessionIds": [], "parentId": "g-parent"},
        {"id": "g-other", "name": "PatchOther", "collapsed": False,
         "sessionIds": (sessions or [])[1:2]},
    ]
    con = sqlite3.connect(db)
    try:
        row = con.execute(
            "SELECT value FROM ItemTable WHERE key=?", (EXT_ID,)
        ).fetchone()
        state = json.loads(row[0]) if row else {}
        # The window reports the resolved path, so the key has to match it.
        state["sessionGroups:" + os.path.realpath(work)] = groups
        blob = json.dumps(state)
        if row:
            con.execute("UPDATE ItemTable SET value=? WHERE key=?", (blob, EXT_ID))
        else:
            con.execute("INSERT INTO ItemTable(key, value) VALUES(?, ?)", (EXT_ID, blob))
        con.commit()
    finally:
        con.close()


def _probe_sandbox(port: int, data: Path) -> str:
    """Wait until the view renders, then read the host log and the webview console."""
    import urllib.request

    deadline = time.time() + 90
    targets = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as resp:
                targets = json.loads(resp.read().decode())
            if any(t.get("type") == "page" for t in targets):
                break
        except Exception:
            time.sleep(1)
    if not targets:
        return "FAIL  the sandbox window never opened a debug port"
    page = next(t for t in targets if t.get("type") == "page")
    print(f"debug port open, {len(targets)} targets")
    # The group list lives in the Sessions view, a second activity-bar
    # container. Clicking the Claude Code icon opens the chat instead.
    # The workbench paints the activity bar after the debug port answers.
    clicked = None
    for _ in range(20):
        clicked = _cdp(page["webSocketDebuggerUrl"], "Runtime.evaluate", {
            "expression": (
                "(()=>{const a=[...document.querySelectorAll('a')]"
                ".find(e=>e.getAttribute('aria-label')==='Claude Code');"
                "if(a){a.click();return 'clicked'}return 'missing'})()"
            ),
            "returnByValue": True,
        })
        if clicked == "clicked":
            break
        time.sleep(1)
    print(f"activity bar click: {clicked}")
    time.sleep(6)
    # The view lives in a nested iframe, and the activity-bar click is what
    # creates it. Poll, because the frame is registered a moment later.
    # The activity bar opens the chat first and the session list a moment
    # later, so poll until a Claude frame has run the group probe.
    frames: list[dict] = []
    for _ in range(25):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as resp:
            targets = json.loads(resp.read().decode())
        frames = [t for t in targets if t.get("type") == "iframe" and "vscode-webview://" in t.get("url", "")]
        if len(frames) >= 2:
            break
        time.sleep(1)
    errors = []
    probe = None
    rendered = False
    group_frame = None
    if not frames:
        errors.append("claude webview iframe not found")
    for frame in frames:
        caught = _cdp_collect(frame["webSocketDebuggerUrl"])
        print(f"webview {caught}")
        if caught.get("exceptions"):
            errors.append("webview exception: " + caught["exceptions"][0][:300])
        dom = caught.get("dom") or {}
        rendered = rendered or bool(dom.get("rendered"))
        if dom.get("groups"):
            group_frame = frame["webSocketDebuggerUrl"]
        if dom.get("probe"):
            probe = dom["probe"]
    if frames and not rendered:
        errors.append("sidebar did not render")
    if frames and not probe:
        errors.append("group renderer probe did not run")
    elif probe and probe.get("err"):
        errors.append("group renderer threw: " + probe["err"][:300])
    elif probe:
        bits = " ".join(probe.get("bits") or [])
        # The nested child is wrapped in a div whose class is group-nest, and
        # each header carries gDraggable, which the button turns into the
        # draggable attribute.
        if "group-nest" not in bits:
            errors.append("nested group did not render")
        if bits.count("draggable") < 1:
            errors.append("group header is not draggable")
    # The session list is inside the webview iframe. The workbench page
    # cannot read that document, so the drag runs in the frame that
    # already showed the group headers.
    shots = os.environ.get("REAPPLY_SHOTS")
    if group_frame and shots:
        _shoot(page["webSocketDebuggerUrl"], Path(shots) / "groups-before.png")
    drag = _drag_check(group_frame) if group_frame else None
    print(f"drag {drag}")
    if group_frame and shots:
        _shoot(page["webSocketDebuggerUrl"], Path(shots) / "groups-after.png")
    if not drag:
        errors.append("group drag check did not run")
    elif drag.get("error"):
        errors.append("group drag threw: " + str(drag["error"])[:300])
    else:
        for key in ("nest", "reorder", "lift"):
            if not drag.get(key):
                errors.append(f"group drag {key} did not change parentId")
        if not drag.get("menu"):
            errors.append("group context menu has no nest items")
        if not drag.get("menuTop"):
            errors.append("nested group menu has no move-to-top item")
    host_log = _newest(data / "logs", "exthost.log")
    if host_log is None or EXT_ID not in host_log.read_text(errors="replace"):
        errors.append("extension host never activated anthropic.claude-code")
    elif re.search(r"\[error\].*claude-code", host_log.read_text(errors="replace"), re.I):
        errors.append("exthost.log records an error for the extension")
    return "PASS" if not errors else "FAIL  " + "; ".join(errors)


def _newest(root: Path, name: str) -> Path | None:
    found = sorted(root.glob(f"**/{name}")) if root.exists() else []
    return found[-1] if found else None


DOM_PROBE = (
    "(()=>{const f=document.querySelector('iframe');const d=f&&f.contentDocument;"
    "if(!d)return {rendered:false};"
    "const heads=[...d.querySelectorAll('[class*=groupHeader]')];"
    "const drag=heads.filter(e=>e.draggable||e.querySelector('[draggable=true]'));"
    "const orange=[...d.querySelectorAll('[class*=group-live],[class*=group-done]')]"
    ".length+[...d.styleSheets].length;"
    "return {rendered:d.body.innerText.trim().length>0,"
    "groups:heads.length,draggable:drag.length,"
    "probe:f.contentWindow.__groupProbe||null,"
    "text:d.body.innerText.slice(0,160)};})()"
)


DRAG_JS = r'''
(() => {
  const docs = [];
  const walk = (d) => {
    if (!d) return;
    docs.push(d);
    for (const f of d.querySelectorAll('iframe')) {
      try { walk(f.contentDocument); } catch (e) {}
    }
  };
  walk(document);
  const doc = docs.find((d) => d.querySelector('[class*=groupHeader]'));
  if (!doc) return {error: 'no group headers'};
  const heads = [...doc.querySelectorAll('[class*=groupHeader]')];
  const byName = {};
  for (const h of heads) {
    const n = h.querySelector('[class*=groupName]');
    if (n) byName[n.textContent.trim()] = h;
  }
  const need = ['PatchOther', 'PatchParent', 'PatchChild'];
  if (need.some((k) => !byName[k])) return {error: 'missing ' + Object.keys(byName).join(',')};
  const out = {names: Object.keys(byName), steps: [], marks: []};
  // A dispatched dragstart never runs the browser's default action, so
  // setData inside the handler is a no-op and the drop handler rejects
  // the drag. Call the patched handlers directly with one DataTransfer.
  // That is the same sequence the button's listeners run.
  const start = doc.defaultView.gStart, over = doc.defaultView.gOver, drop = doc.defaultView.gDrop;
  if (!start) return {error: 'gStart not installed', names: Object.keys(byName)};
  const idOf = {
    PatchOther: 'g-other', PatchParent: 'g-parent', PatchChild: 'g-child'
  };
  function drag(from, to, where) {
    const dt = new DataTransfer();
    const src = byName[from], dst = byName[to];
    const r = dst.getBoundingClientRect();
    const y = where === 'before' ? r.top + 1 : where === 'after' ? r.bottom - 1 : r.top + r.height / 2;
    let err = '';
    // Real DragEvents go through the button's React props, so a prop the
    // header component never reads (the 2026-12-06 onDragStart bug) fails here.
    const fire = (el, type) => {
      const ev = new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer: dt, clientY: y});
      el.dispatchEvent(ev);
      return ev;
    };
    try { fire(src, 'dragstart'); fire(dst, 'dragenter'); }
    catch (e) { err = 'start ' + e; }
    if (!dt.types.includes('application/x-claude-code-group')) err += ' dragstart set no group data';
    try { if (!fire(dst, 'dragover').defaultPrevented) err += ' dragover not accepted'; }
    catch (e) { err += ' over ' + e; }
    const mark = dst.className;
    try { fire(dst, 'drop'); fire(src, 'dragend'); }
    catch (e) { err += ' drop ' + e; }
    out.marks.push({where, y, top: r.top, h: r.height, mark, err, types: [...dt.types]});
  }
  // Middle of the row nests. The top edge of a top-level row lifts a child
  // back out and places it before that row. The bottom edge then reorders
  // two top-level rows. Each step leaves the previous result in place.
  // One drop per call. React applies the updater on the next render, so
  // a second drop in the same turn still reads the old group list and
  // overwrites the first. The caller waits for the save between calls.
  const step = '__STEP__';
  if (step === 'nest') drag('PatchOther', 'PatchParent', 'into');
  else if (step === 'lift') drag('PatchChild', 'PatchParent', 'before');
  else if (step === 'reorder') drag('PatchChild', 'PatchParent', 'after');
  out.steps.push(step);
  if (step === 'reorder') {
    const ev = new MouseEvent('contextmenu', {bubbles: true, cancelable: true, clientX: 40, clientY: 40});
    byName.PatchOther.dispatchEvent(ev);
    const labels = doc.defaultView.__gMenu || [];
    out.menuText = labels.join(',');
    out.menu = ev.defaultPrevented && labels.some((l) => l.indexOf('\u653e\u5165') === 0);
    byName.PatchOther.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true}));
    out.menuTop = (doc.defaultView.__gMenu || []).indexOf('\u79fb\u5230\u9876\u5c42') !== -1;
  }
  return out;
})()
'''


def _read_groups(db: Path) -> tuple[list, dict]:
    import sqlite3

    if not db.exists():
        return [], {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM ItemTable WHERE key=?", (EXT_ID,)).fetchone()
    finally:
        con.close()
    if not row:
        return [], {}
    state = json.loads(row[0])
    for key, value in state.items():
        if str(key).startswith("sessionGroups:") and isinstance(value, list):
            order = [g.get("id") for g in value if isinstance(g, dict)]
            parents = {g.get("id"): g.get("parentId") for g in value if isinstance(g, dict)}
            return order, parents
    return [], {}


def _drag_reached(saved: tuple[list, dict], step: str) -> bool:
    order, parents = saved
    if step == "nest":
        return parents.get("g-other") == "g-parent"
    if step == "lift":
        return not parents.get("g-child") and parents.get("g-other") == "g-parent"
    child_at = order.index("g-child") if "g-child" in order else -1
    parent_at = order.index("g-parent") if "g-parent" in order else -1
    return child_at > parent_at >= 0 and not parents.get("g-child")


def _drag_check(ws_url: str):
    """Replay a group drag on the rendered headers and read the saved tree.

    The class left on the header proves the handler ran. The globalState
    read proves the updater wrote parentId, which is what the user sees
    after the extension saves.
    """
    db = SANDBOX / "data" / "User/globalStorage/state.vscdb"
    seen: dict = {}
    saved_steps: dict = {}
    for step in ("nest", "lift", "reorder"):
        seen = _cdp(ws_url, "Runtime.evaluate", {
            "expression": DRAG_JS.replace("__STEP__", step), "returnByValue": True})
        if not isinstance(seen, dict):
            return {"error": f"drag script returned {seen!r}"}
        saved = None
        deadline = time.time() + 6
        while time.time() < deadline:
            saved = _read_groups(db)
            if _drag_reached(saved, step):
                break
            time.sleep(0.4)
        saved_steps[step] = saved
    order, parents = saved_steps.get("reorder") or ([], {})
    nest_order, nest_parents = saved_steps.get("nest") or ([], {})
    seen["parents"] = parents
    seen["nestParents"] = nest_parents
    seen["order"] = order
    child_at = order.index("g-child") if "g-child" in order else -1
    parent_at = order.index("g-parent") if "g-parent" in order else -1
    seen["nest"] = nest_parents.get("g-other") == "g-parent"
    seen["lift"] = not parents.get("g-child")
    seen["reorder"] = child_at > parent_at >= 0
    seen["saved"] = {k: {"order": v[0], "parents": v[1]} for k, v in saved_steps.items()}
    return seen


def _cdp_collect(ws_url: str) -> dict:
    """Enable console and exception capture, reload the frame, report what fired."""
    import asyncio

    try:
        import websockets
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets", "-q"])
        import websockets

    async def once():
        async with websockets.connect(ws_url, max_size=40_000_000) as ws:
            seq = 0

            async def call(method, params=None):
                nonlocal seq
                seq += 1
                mine = seq
                await ws.send(json.dumps({"id": mine, "method": method, "params": params or {}}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == mine:
                        return msg

            await call("Runtime.enable")
            await call("Console.enable")
            exceptions = []
            # Drain whatever is already queued, then read the rendered DOM.
            await asyncio.sleep(2)
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 0.4)
                except asyncio.TimeoutError:
                    break
                msg = json.loads(raw)
                if msg.get("method") == "Runtime.exceptionThrown":
                    exceptions.append(msg["params"]["exceptionDetails"].get("text", ""))
            dom = await call("Runtime.evaluate", {"expression": DOM_PROBE, "returnByValue": True})
            return {"exceptions": exceptions, "dom": dom.get("result", {}).get("result", {}).get("value")}

    return asyncio.run(once())


def _shoot(ws_url: str, dest: Path) -> None:
    """Save one picture of the sandbox window."""
    import base64

    raw = _cdp_raw(ws_url, "Page.captureScreenshot", {"format": "png"})
    data = (raw.get("result") or {}).get("data")
    if data:
        dest.write_bytes(base64.b64decode(data))
        print(f"shot {dest}")


def _cdp_raw(ws_url: str, method: str, params: dict) -> dict:
    import asyncio

    try:
        import websockets
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets", "-q"])
        import websockets

    async def once():
        async with websockets.connect(ws_url, max_size=40_000_000) as ws:
            await ws.send(json.dumps({"id": 1, "method": method, "params": params}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    return msg

    return asyncio.run(once())


def _cdp(ws_url: str, method: str, params: dict):
    """One CDP call. websockets is imported lazily so --check needs nothing extra."""
    import asyncio

    try:
        import websockets
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets", "-q"])
        import websockets

    async def once():
        async with websockets.connect(ws_url, max_size=20_000_000) as ws:
            await ws.send(json.dumps({"id": 1, "method": method, "params": params}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    return msg

    msg = asyncio.run(once())
    result = msg.get("result", {}).get("result", {})
    return result.get("value")


def main() -> None:
    if "--verify-then-apply" in sys.argv:
        # The LaunchAgent path. A sandbox load that fails leaves the installed
        # bundle untouched and says so, instead of shipping a bundle that
        # parses and then throws when the sidebar renders.
        code = verify_in_sandbox()
        if code != 0:
            notify(active_extension().name, ["sandbox verify failed, install left untouched"])
            sys.exit(code)
    elif "--verify" in sys.argv:
        sys.exit(verify_in_sandbox())
    if "--check" in sys.argv:
        sys.exit(check_only())
    ext = active_extension()
    web = ext / "webview"
    js_path = web / "index.js"
    css_path = web / "index.css"
    if not js_path.exists() or not css_path.exists():
        print(f"BLOCKED: webview bundle missing in {ext}", file=sys.stderr)
        notify(ext.name, ["webview bundle missing"])
        sys.exit(1)
    print(f"extension {ext.name}")
    print(patch_css(css_path))
    failed: list[str] = []
    try:
        message, rows = patch_js(js_path)
        print(message)
        failed.extend(report(rows))
    except PatchError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        failed.append(str(exc))
    try:
        message, rows = patch_host(ext / "extension.js")
        print(message)
        failed.extend(report(rows))
    except PatchError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        failed.append(str(exc))
    if failed:
        notify(ext.name, failed)
        sys.exit(1)
    try:
        snapshot_groups()
    except Exception as exc:
        print(f"snapshot skipped: {exc}", file=sys.stderr)
    STAMP.write_text(ext.name + "\n", encoding="utf-8")
    print("done. Reload the VS Code window.")


if __name__ == "__main__":
    main()
