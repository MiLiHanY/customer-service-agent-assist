# AssistBar, the docking shell

[简体中文](README.md) | **English**

A small Windows program that pins the agent sidebar to one edge of the screen and reserves that space, so other windows do not cover it when maximised. Between calls it can collapse to a narrow strip, and it expands automatically when a call comes in. It does not take keyboard focus, and it has a tray icon.

The system works without it. The hub falls back to an Edge app-mode window, and after that to the default browser (`[hub] ui_window` in `config.toml`).

## Building

The repository contains source only. Build it yourself on Windows by double-clicking `build.bat`.

- It uses the .NET Framework 4.x compiler that ships with Windows (`Framework\v4.0.30319\csc.exe`). No development tools need to be installed.
- The script downloads the `Microsoft.Web.WebView2` package from the official NuGet address (a pinned version, with a SHA-256 check) and takes two DLLs from it.
- The output goes to `out\AssistBar\`. On start-up the hub looks for `外壳/out/AssistBar/AssistBar.exe` by itself.

Running it needs .NET Framework 4.8 (or a newer 4.x) and the WebView2 runtime. Windows 11 usually has both.

## Configuration

`out\AssistBar\assistbar.json` (copied from `src\assistbar.json` on the first build):

| Key | Meaning |
|---|---|
| `hub_url`, `seat_id` | Hub address and seat ID. When the hub starts the shell it rewrites these from `config.toml` |
| `edge` | Which side to dock on: `right` or `left` |
| `width`, `collapsed_width` | Width when expanded and when collapsed (at 100% scaling) |
| `auto_expand_on_call` | Expand automatically on an incoming call |
| `start_collapsed` | Start collapsed |

## Contract with the page

The shell embeds the `/seat` web page. The two sides talk over the WebView2 message channel (the page's end is at the bottom of `web/seat.html`):

- Page → shell: `{type:'ready'}`, `{type:'collapsed', value}`, `{type:'line', state:'idle'|'incoming'|'talking'}`
- Shell → page: `{type:'set_collapsed', value}`

## What was verified

Checked on one Windows 11 PC at 175% scaling: space reservation, collapse and expand, expand on incoming call, no focus stealing, tray icon, single instance, reconnect after the link drops, and releasing the reserved space on exit.

Not checked: Windows 10; switching between 100% and 150% scaling while running; hot-plugging monitors; whether focus stays in the search box while choosing candidates in a pinyin input method.
