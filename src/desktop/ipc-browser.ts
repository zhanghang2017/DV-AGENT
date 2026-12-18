import { BrowserWindow, Menu } from 'electron';
import type { OverlayManager } from './overlay-manager.js';
import { address, isInternalUrl, type Tabs } from './tabs.js';

export interface IpcBrowserDeps {
  win: BrowserWindow;
  tabs: Tabs;
  overlays: OverlayManager;
  getId: (value: unknown) => string;
}

export function handleBrowserIpcMethod(deps: IpcBrowserDeps, method: string, args: any): { handled: true; value: any } | { handled: false } {
  const { win, tabs, overlays, getId } = deps;
  switch (method) {
    case 'tab.new':
      return { handled: true, value: tabs.create(typeof args?.url === 'string' && args.url ? address(args.url) : '') };
    case 'tab.select':
      return { handled: true, value: tabs.select(getId(args.id)) };
    case 'tab.close':
      return { handled: true, value: tabs.close(getId(args.id)) };
    case 'tab.menu': {
      const id = getId(args.id);
      const tab = tabs.get(id);
      const index = tabs.items.indexOf(tab);
      Menu.buildFromTemplate([
        { label: '在右侧新建标签页', click: () => tabs.create('', { afterId: id }) },
        { type: 'separator' },
        { label: '重新加载', enabled: !!tab.url && !isInternalUrl(tab.url), click: () => tabs.reload(id) },
        { label: '复制标签页', click: () => tabs.duplicate(id) },
        { type: 'separator' },
        { label: '关闭标签页', click: () => tabs.close(id) },
        { label: '关闭其他标签页', enabled: tabs.items.length > 1, click: () => tabs.closeOthers(id) },
        { label: '关闭右侧标签页', enabled: index >= 0 && index < tabs.items.length - 1, click: () => tabs.closeRight(id) },
      ]).popup({ window: win });
      return { handled: true, value: undefined };
    }
    case 'navigate':
      overlays.setOmniboxOpen(false);
      if (typeof args.url !== 'string') throw new Error('无效网址');
      return { handled: true, value: tabs.navigate(tabs.active, args.url) };
    case 'navigation':
      return { handled: true, value: tabs.action(String(args.action)) };
    case 'cert.proceed':
      return { handled: true, value: tabs.proceedUnsafe(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined) };
    case 'cert.back':
      tabs.backToSafety(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined);
      return { handled: true, value: true };
    case 'find.open':
      overlays.setFindOverlayOpen(!!args.open);
      return { handled: true, value: overlays.findOverlayOpen };
    case 'find.query':
      return { handled: true, value: tabs.find(String(args.text ?? ''), args.forward !== false, !!args.findNext) };
    case 'tab.zoom': {
      const mode = args.mode === 'in' || args.mode === 'out' ? args.mode : 'reset';
      const factor = tabs.zoom(mode);
      const active = tabs.items.find((t) => t.id === tabs.active);
      const hasPage = !!active?.url && !isInternalUrl(active.url);
      if (overlays.browserMenuOpen && !overlays.browserMenuView.webContents.isDestroyed()) {
        overlays.browserMenuView.webContents.send('app:event', { type: 'menu-data', zoom: Math.round(factor * 100), hasPage });
      }
      return { handled: true, value: factor };
    }
    case 'devtools.toggle':
      overlays.setBrowserMenuOpen(false);
      tabs.toggleDevTools();
      return { handled: true, value: undefined };
    default:
      return { handled: false };
  }
}
