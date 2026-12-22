# Phase 0: Official `@playwright/mcp` Validation & Browser Host Decision

## 1. Pinned Official Version & Dependencies

- **Package**: `@playwright/mcp@0.0.88` (pinned with `--save-exact` in `package.json` & `package-lock.json`)
- **Upstream dependencies**: `playwright@1.67.0-alpha-2026-12-17`, `playwright-core@1.67.0-alpha-2026-12-17`
- **Public official entrypoints**:
  - CLI (`cli.js`): stdio/SSE MCP server
  - Programmatic API (`index.js`): `createConnection(config?: Config, contextGetter?: () => Promise<BrowserContext>): Promise<Server>`
- **Validation test suite**: `tests/official-playwright-mcp.test.mjs` (3/3 passing on real `@playwright/mcp@0.0.88`, Chrome, and Electron 45.5.0 `WebContentsView`)

## 2. Official `tools/list` Inventory (`@playwright/mcp@0.0.88`)

Discovered 25 tools via real MCP `tools/list` (`webmcp: false`):

| Tool Name | ReadOnly | Destructive | Required Params | Policy Classification |
|---|---|---|---|---|
| `browser_snapshot` | true | false | (none) | Read-only (allowed on authorized & shared read-only tabs) |
| `browser_find` | true | false | (none) | Read-only |
| `browser_take_screenshot` | true | false | `scale` | Read-only (returns inline PNG + optional file) |
| `browser_console_messages` | true | false | `level` | Read-only |
| `browser_network_requests` | true | false | `static` | Read-only |
| `browser_network_request` | true | false | `index` | Read-only |
| `browser_wait_for` | true | false | (none) | Read-only |
| `browser_click` | false | true | `target` | Interactive write |
| `browser_type` | false | true | `target`, `text` | Interactive write |
| `browser_fill_form` | false | true | `fields` | Interactive write |
| `browser_select_option` | false | true | `target`, `values` | Interactive write |
| `browser_hover` | false | true | `target` | Interactive write |
| `browser_drag` | false | true | `startTarget`, `endTarget` | Interactive write |
| `browser_drop` | false | true | `target` | Interactive write + file access |
| `browser_press_key` | false | true | `key` | Interactive write |
| `browser_file_upload` | false | true | (none) | Interactive write + file confirmation |
| `browser_handle_dialog` | false | true | `accept` | Interactive write |
| `browser_navigate` | false | true | `url` | Navigation (origin & policy checked) |
| `browser_navigate_back` | false | true | (none) | Navigation |
| `browser_tabs` | false | true | `action` | Tab lifecycle (scoped to authorized session tabs) |
| `browser_close` | false | true | (none) | Lifecycle (blocked from closing user browser/shell) |
| `browser_resize` | false | true | `width`, `height` | Viewport control |
| `browser_emulate_media` | false | true | (none) | Media emulation |
| `browser_evaluate` | false | true | `function` | Script execution (write-authorized; blocked on shared read-only tabs) |
| `browser_run_code_unsafe` | false | true | (none) | **Blocked by default** (arbitrary server-side Playwright execution) |

> **Key schema note**: In `@playwright/mcp@0.0.88`, element-targeting tools (`browser_click`, `browser_type`, `browser_hover`, `browser_select_option`, `browser_take_screenshot`, `browser_evaluate`) use `target` (e.g. `"e12"`, `"f2e2"`) rather than `ref`. All schemas MUST be discovered dynamically from `tools/list` and never hand-authored.

## 3. Real Capability Verification (Phase 0.1)

Executed over real MCP stdio (`StdioClientTransport`) against local fixture server:
- Normal form input & submit (`browser_type` + `browser_click`): **PASS**
- Delayed DOM auto-wait (`browser_wait_for` + `browser_snapshot` + `browser_click`): **PASS**
- Same-origin & cross-origin iframes (`f1e2`, `f2e2` in official snapshot + `browser_click`): **PASS**
- Canvas click (`browser_click` on canvas target): **PASS**
- Full-page & element screenshots (`browser_take_screenshot` with `imageResponses: 'allow'`): **PASS** — returns valid inline base64 PNG (`89 50 4E 47 ...`)
- File upload via file chooser (`browser_click` on file input + `browser_file_upload`): **PASS**
- Async Promise + JSON evaluation (`browser_evaluate`): **PASS**

## 4. Browser Host Architecture Comparison (Phase 0.2 & 0.3)

| Option | Isolation & Security | Electron UI / User Handoff | Verdict |
|---|---|---|---|
| **A. Raw CLI `--cdp-endpoint` to Electron** | **FAIL** — Phase 0.2 proved `browser_tabs(list)` exposes `DV-AGENT Shell` + all 3 tabs across `persist:profile-a` and `persist:profile-b` in a flat index list. Also requires passing CDP endpoint to a child process. | Shares Electron tabs, but cannot isolate profiles or protect shell window. | **Rejected** |
| **B. In-process official `createConnection(config, contextGetter)` with Host-scoped `BrowserContext` over Electron `WebContentsView`** | **PASS** — Phase 0.3 proved each session's `browser_tabs(list)` sees **only** its authorized `Page` resolved strictly by authoritative Electron CDP `targetId` (zero visibility of shell window, same-URL sibling tabs, or other profiles). Out-of-scope `browser_tabs(select, index: 1)` fails. CDP endpoint stays strictly inside Electron Main Process memory and is never exposed to Python, skills, or the model. | **Full native UX** — user tabs, persistent logins, bookmarks, background research tabs, and seamless user handoff remain intact; MCP disconnect never closes user tabs or clears sessions. | **Selected** |
| **C. Standalone Playwright-managed Chromium** | Strong process isolation per session. | Loses native Electron `WebContentsView` tab integration, shared user logins, and seamless in-window user handoff. | **Fallback only** (not needed since Option B passed all isolation & stability checks) |

## 5. Production Security & Lifecycle Architecture (Converged)

1. **In-process trusted hosting (`BuiltinMcpRegistry`)**: Run `@playwright/mcp@0.0.88` via `createConnection(config, contextGetter)` inside Electron Main Process (`DesktopHost`) over `InMemoryTransport`. Both main runs and worker subagents execute official Playwright tools exclusively through `BuiltinMcpRegistry.callTool('playwright', ...)`. Never expose the CDP WebSocket URL or credentials to Python, external MCP servers, skills, environment variables, or model context.
2. **Authenticated loopback CDP bridge (`ProtectedElectronCdpBridge`)**: Zero `--remote-debugging-port` exposure and zero `DevToolsActivePort` files on disk. Connects exclusively via an in-process authenticated loopback WebSocket (256-bit random path token + `Authorization: Bearer <token>`) backed by per-`WebContents` `webContents.debugger`. Enforces active `profileId` isolation, detaches on profile switch (`onProfileChanged`), and redacts credentials from all errors and diagnostics.
3. **Host-scoped `BrowserContext` & 5-state execution lifecycle**: Bind every session strictly by authoritative Electron CDP `targetId`. Filter `context.pages()` and `context.on('page')` to only the session's authorized `Page`(s); intercept `context.close()` so MCP teardown never closes user Electron windows or tabs. Track per-tab execution state (`idle`, `executing`, `cancelling`, `outcome_unknown`, `recovering`) so cancelled/disconnected operations remain quarantined until verified recovery or controlled page destruction.
4. **Controlled per-run file & media management**: Configure per-run `outputDir` with `allowUnrestrictedFileAccess: false`. Verify `realpath` containment for snapshot/screenshot files, register screenshots into `ChatImages` before reporting completion, stage uploads with SHA-256 TOCTOU verification before critical confirmation, and clean up temporary run directories on `release(runId)` / `dispose()`.
5. **Sensitive data protection & default tool policy**: Exclude `browser_run_code_unsafe` from the published catalog by default. Redact sensitive headers/tokens/secrets uniformly across all official MCP tool outputs and saved snapshot files, block automated password/CAPTCHA entry (`HANDOFF_REQUIRED`) in favor of user handoff, and route unrecognized newly-discovered tools through fail-closed `critical: true` confirmation.
