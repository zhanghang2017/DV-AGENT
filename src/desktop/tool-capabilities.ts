/**
 * Unified, Host-owned tool capability descriptor registry.
 *
 * All browser automation tools (discovered dynamically from `@playwright/mcp`) and
 * product-independent tools share this single capability contract.
 * TypeScript Host enforces policy directly from these descriptors and embeds them
 * into the catalog synced to Python Runtime so both layers share one source of truth.
 *
 * Dynamically discovered tools not present in this table fail closed with
 * `access: 'unknown'`, `confirmation: 'critical'`, `workerAllowed: false`,
 * `mutatesPage: true`, `evidenceEligible: false`.
 */

export type ToolAccessKind = 'read' | 'write' | 'navigation' | 'tab' | 'eval' | 'unknown';
export type ToolConfirmationPolicy = 'none' | 'origin' | 'critical';
export type VisualInvalidationRule = 'none' | 'invalidate_target' | 'invalidate_on_navigate';
export type ToolFileAccess = 'none' | 'upload' | 'read' | 'output';
export type ToolResultTrust = 'trusted' | 'untrusted_page' | 'untrusted_script';

export interface ToolCapabilities {
  access: ToolAccessKind;
  mutatesPage: boolean;
  workerAllowed: boolean;
  confirmation: ToolConfirmationPolicy;
  visualInvalidation: VisualInvalidationRule;
  evidenceEligible: boolean;
  fileAccess: ToolFileAccess;
  resultTrust: ToolResultTrust;
  deferred: boolean;
  requiresRunBrowserAuth?: boolean;
}

export type BrowserOperationScope = 'navigate' | 'interact' | 'tabs';

const UNKNOWN_TOOL_CAPABILITIES: Readonly<ToolCapabilities> = Object.freeze({
  access: 'unknown',
  mutatesPage: true,
  workerAllowed: false,
  confirmation: 'critical',
  visualInvalidation: 'invalidate_target',
  evidenceEligible: false,
  fileAccess: 'none',
  resultTrust: 'untrusted_page',
  deferred: true,
  requiresRunBrowserAuth: true,
});

const READ_PAGE: ToolCapabilities = {
  access: 'read',
  mutatesPage: false,
  workerAllowed: true,
  confirmation: 'origin',
  visualInvalidation: 'none',
  evidenceEligible: true,
  fileAccess: 'output',
  resultTrust: 'untrusted_page',
  deferred: false,
  requiresRunBrowserAuth: false,
};

const READ_DIAGNOSTIC: ToolCapabilities = {
  access: 'read',
  mutatesPage: false,
  workerAllowed: false,
  confirmation: 'origin',
  visualInvalidation: 'none',
  evidenceEligible: true,
  fileAccess: 'output',
  resultTrust: 'untrusted_page',
  deferred: true,
  requiresRunBrowserAuth: false,
};

const WRITE_INTERACTION: ToolCapabilities = {
  access: 'write',
  mutatesPage: true,
  workerAllowed: false,
  confirmation: 'origin',
  visualInvalidation: 'invalidate_target',
  evidenceEligible: false,
  fileAccess: 'none',
  resultTrust: 'trusted',
  deferred: true,
  requiresRunBrowserAuth: true,
};

const WRITE_FILE_UPLOAD: ToolCapabilities = {
  access: 'write',
  mutatesPage: true,
  workerAllowed: false,
  confirmation: 'critical',
  visualInvalidation: 'invalidate_target',
  evidenceEligible: false,
  fileAccess: 'upload',
  resultTrust: 'trusted',
  deferred: true,
  requiresRunBrowserAuth: true,
};

const NAVIGATION: ToolCapabilities = {
  access: 'navigation',
  mutatesPage: true,
  workerAllowed: true,
  confirmation: 'origin',
  visualInvalidation: 'invalidate_on_navigate',
  evidenceEligible: false,
  fileAccess: 'none',
  resultTrust: 'trusted',
  deferred: true,
  requiresRunBrowserAuth: true,
};

/**
 * Single authoritative capability table for official `@playwright/mcp` and
 * product-independent Host tools.
 */
export const BROWSER_TOOL_CAPABILITIES: Readonly<Record<string, ToolCapabilities>> = Object.freeze({
  // Official @playwright/mcp read/inspection tools
  browser_snapshot: READ_PAGE,
  browser_find: READ_PAGE,
  browser_inspect: READ_PAGE,
  browser_take_screenshot: {
    ...READ_PAGE,
    resultTrust: 'trusted',
  },
  browser_wait_for: {
    access: 'read',
    mutatesPage: false,
    workerAllowed: true,
    confirmation: 'origin',
    visualInvalidation: 'none',
    evidenceEligible: false,
    fileAccess: 'none',
    resultTrust: 'trusted',
    deferred: false,
  },
  browser_console_messages: READ_DIAGNOSTIC,
  browser_network_requests: READ_DIAGNOSTIC,
  browser_network_request: READ_DIAGNOSTIC,

  // Official @playwright/mcp write/interaction tools
  browser_click: WRITE_INTERACTION,
  browser_type: WRITE_INTERACTION,
  browser_fill_form: WRITE_INTERACTION,
  browser_select_option: WRITE_INTERACTION,
  browser_hover: WRITE_INTERACTION,
  browser_press_key: WRITE_INTERACTION,
  browser_handle_dialog: WRITE_INTERACTION,
  browser_close: {
    access: 'tab',
    mutatesPage: true,
    workerAllowed: false,
    confirmation: 'origin',
    visualInvalidation: 'invalidate_target',
    evidenceEligible: false,
    fileAccess: 'none',
    resultTrust: 'trusted',
    deferred: true,
    requiresRunBrowserAuth: true,
  },
  browser_drag: WRITE_INTERACTION,
  browser_resize: WRITE_INTERACTION,
  browser_emulate_media: WRITE_INTERACTION,
  browser_file_upload: WRITE_FILE_UPLOAD,
  browser_drop: { ...WRITE_FILE_UPLOAD, deferred: true },

  // Official @playwright/mcp script evaluation
  browser_evaluate: {
    access: 'eval',
    mutatesPage: true,
    workerAllowed: false,
    confirmation: 'origin',
    visualInvalidation: 'invalidate_target',
    evidenceEligible: false,
    fileAccess: 'none',
    resultTrust: 'untrusted_script',
    deferred: true,
    requiresRunBrowserAuth: true,
  },

  // Official @playwright/mcp navigation & tab lifecycle
  browser_navigate: NAVIGATION,
  browser_navigate_back: { ...NAVIGATION, workerAllowed: false },
  browser_tabs: {
    access: 'tab',
    mutatesPage: false,
    workerAllowed: false,
    confirmation: 'origin',
    visualInvalidation: 'none',
    evidenceEligible: true,
    fileAccess: 'none',
    resultTrust: 'trusted',
    deferred: true,
    requiresRunBrowserAuth: true,
  },

  // Product-independent tools
  readImage: {
    access: 'read',
    mutatesPage: false,
    workerAllowed: true,
    confirmation: 'none',
    visualInvalidation: 'none',
    evidenceEligible: true,
    fileAccess: 'read',
    resultTrust: 'trusted',
    deferred: false,
  },
  web_search: {
    access: 'read',
    mutatesPage: false,
    workerAllowed: true,
    confirmation: 'origin',
    visualInvalidation: 'none',
    evidenceEligible: false,
    fileAccess: 'none',
    resultTrust: 'untrusted_page',
    deferred: false,
  },
  web_fetch: {
    access: 'read',
    mutatesPage: false,
    workerAllowed: true,
    confirmation: 'origin',
    visualInvalidation: 'none',
    evidenceEligible: true,
    fileAccess: 'none',
    resultTrust: 'untrusted_page',
    deferred: false,
  },
});

export function getBrowserToolCapabilities(name: string): ToolCapabilities {
  return BROWSER_TOOL_CAPABILITIES[name] ?? UNKNOWN_TOOL_CAPABILITIES;
}

export function browserOperationScopeForTool(
  name: string,
  args?: Record<string, unknown>,
): BrowserOperationScope | null {
  if (name === 'browser_tabs') {
    const action = typeof args?.action === 'string' ? args.action.trim().toLowerCase() : 'list';
    return action === 'list' ? null : 'tabs';
  }
  const caps = getBrowserToolCapabilities(name);
  if (!caps.requiresRunBrowserAuth) return null;
  if (caps.access === 'navigation') return 'navigate';
  if (caps.access === 'tab') return 'tabs';
  return 'interact';
}

function officialToolsWhere(predicate: (caps: ToolCapabilities, name: string) => boolean): Set<string> {
  return new Set(
    Object.entries(BROWSER_TOOL_CAPABILITIES)
      .filter(([name, caps]) => name.startsWith('browser_') && predicate(caps, name))
      .map(([name]) => name),
  );
}

export const OFFICIAL_READONLY_TOOLS = officialToolsWhere((c) => c.access === 'read');
export const OFFICIAL_WRITE_TOOLS = officialToolsWhere((c) => c.access === 'write');
export const OFFICIAL_EVAL_TOOLS = officialToolsWhere((c) => c.access === 'eval');
export const OFFICIAL_NAVIGATION_TOOLS = officialToolsWhere((c) => c.access === 'navigation');
export const OFFICIAL_TAB_TOOLS = officialToolsWhere((c) => c.access === 'tab');
export const OFFICIAL_FILE_UPLOAD_TOOLS = officialToolsWhere((c) => c.fileAccess === 'upload');
export const RESEARCH_OFFICIAL_TOOLS = officialToolsWhere((c) => c.workerAllowed);
