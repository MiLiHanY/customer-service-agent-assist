# 停靠外壳 AssistBar

**简体中文** | [English](README.en.md)

Windows 上的一个小程序：把坐席侧边栏贴在屏幕一侧并占住位置，别的窗口最大化不会盖住它。不通话时可以收成窄边，来电时自动展开。不抢键盘焦点，有托盘图标。

没有它也能用：中枢会改用 Edge 的应用模式窗口，再不行用默认浏览器（`config.toml` 的 `[hub] ui_window`）。

## 编译

仓库里只有源码，要在 Windows 上自己编译：双击 `build.bat`。

- 用的是系统自带的 .NET Framework 4.x 编译器（`Framework\v4.0.30319\csc.exe`），不需要装开发工具。
- 脚本会从 NuGet 官方地址下载 `Microsoft.Web.WebView2` 包（固定版本，校验 SHA-256），取出其中两个 DLL。
- 结果在 `out\AssistBar\`。中枢启动时会自己去找 `外壳/out/AssistBar/AssistBar.exe`。

运行需要 .NET Framework 4.8（或更新的 4.x）和 WebView2 运行时，Windows 11 一般自带。

## 配置

`out\AssistBar\assistbar.json`（第一次编译时从 `src\assistbar.json` 复制）：

| 项 | 说明 |
|---|---|
| `hub_url`、`seat_id` | 中枢地址和坐席号。中枢启动外壳时会按 `config.toml` 改过来 |
| `edge` | 贴在哪一侧：`right` 或 `left` |
| `width`、`collapsed_width` | 展开和收起时的宽度（按 100% 缩放算） |
| `auto_expand_on_call` | 来电时自动展开 |
| `start_collapsed` | 启动时先收起 |

## 和页面的约定

外壳里嵌的就是 `/seat` 这个网页，两边用 WebView2 的消息通道说话（页面那一头在 `web/seat.html` 末尾）：

- 页面 → 外壳：`{type:'ready'}`、`{type:'collapsed', value}`、`{type:'line', state:'idle'|'incoming'|'talking'}`
- 外壳 → 页面：`{type:'set_collapsed', value}`

## 验证情况

在一台 Windows 11（175% 缩放）上验过：占位、收展、来电展开、不抢焦点、托盘、单实例、断线重连、退出后释放占位。

没有验过：Windows 10；100% 和 150% 缩放之间现场切换；显示器热插拔；拼音输入法选词时焦点是否留在搜索框。
