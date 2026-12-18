import type { OverlayManager } from './overlay-manager.js';
import type { Repository } from './repository.js';
import { isInternalUrl, type Tabs } from './tabs.js';

export interface IpcLibraryDeps {
  currentProfile: { id: string } | null | undefined;
  repository: Repository;
  tabs: Tabs;
  overlays: OverlayManager;
  bookmarkedUrls: ReadonlySet<string>;
  syncBookmarkedUrls: () => Promise<void>;
  emit: () => void;
}

export async function handleLibraryIpcMethod(
  deps: IpcLibraryDeps,
  method: string,
  args: any,
): Promise<{ handled: true; value: any } | { handled: false }> {
  const { currentProfile, repository, tabs, overlays } = deps;
  switch (method) {
    case 'history.list':
      return { handled: true, value: !currentProfile ? { items: [] } : repository.call('historyList', { ...args, profileId: currentProfile.id }) };
    case 'history.remove':
      return { handled: true, value: !currentProfile ? true : repository.call('historyRemove', { ...args, profileId: currentProfile.id }) };
    case 'history.clear':
      return { handled: true, value: !currentProfile ? true : repository.call('historyClear', { ...args, profileId: currentProfile.id }) };
    case 'searchHistory.list':
      return { handled: true, value: !currentProfile ? { items: [] } : repository.call('searchHistoryList', { ...args, profileId: currentProfile.id }) };
    case 'searchHistory.remove':
      return { handled: true, value: !currentProfile ? true : repository.call('searchHistoryRemove', { ...args, profileId: currentProfile.id }) };
    case 'searchHistory.clear':
      return { handled: true, value: !currentProfile ? true : repository.call('searchHistoryClear', { ...args, profileId: currentProfile.id }) };
    case 'bookmark.list':
      return { handled: true, value: !currentProfile ? { folders: [], items: [] } : repository.call('bookmarkList', { ...args, profileId: currentProfile.id }) };
    case 'bookmark.save': {
      if (!currentProfile) throw new Error('无痕模式不支持保存书签');
      const res = await repository.call('bookmarkSave', { ...args, profileId: currentProfile.id });
      await deps.syncBookmarkedUrls();
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.toggle': {
      if (!currentProfile) throw new Error('无痕模式不支持保存书签');
      const res = await repository.call('bookmarkToggle', { ...args, profileId: currentProfile.id });
      await deps.syncBookmarkedUrls();
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.remove': {
      if (!currentProfile) return { handled: true, value: false };
      const res = await repository.call('bookmarkRemove', { ...args, profileId: currentProfile.id });
      await deps.syncBookmarkedUrls();
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.move': {
      if (!currentProfile) return { handled: true, value: false };
      const res = await repository.call('bookmarkMove', { ...args, profileId: currentProfile.id });
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.folder.create': {
      if (!currentProfile) throw new Error('无痕模式不支持新建文件夹');
      const res = await repository.call('bookmarkFolderCreate', { ...args, profileId: currentProfile.id });
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.folder.rename': {
      if (!currentProfile) return { handled: true, value: false };
      const res = await repository.call('bookmarkFolderRename', { ...args, profileId: currentProfile.id });
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.folder.remove': {
      if (!currentProfile) return { handled: true, value: false };
      const res = await repository.call('bookmarkFolderRemove', { ...args, profileId: currentProfile.id });
      await deps.syncBookmarkedUrls();
      deps.emit();
      return { handled: true, value: res };
    }
    case 'bookmark.popover': {
      if (!args.open) {
        overlays.setBookmarkOpen(false);
        return { handled: true, value: false };
      }
      if (!currentProfile) return { handled: true, value: false };
      const active = tabs.items.find((t) => t.id === tabs.active);
      if (!active?.url || isInternalUrl(active.url)) return { handled: true, value: false };
      overlays.setDownloadsOpen(false);
      overlays.setOmniboxOpen(false);
      overlays.setBrowserMenuOpen(false);
      const already = deps.bookmarkedUrls.has(active.url);
      if (!already) {
        await repository.call('bookmarkSave', { profileId: currentProfile.id, url: active.url, title: active.title, folderId: `${currentProfile.id}:bar` });
        await deps.syncBookmarkedUrls();
        deps.emit();
      }
      const [saved, list] = await Promise.all([
        repository.call('bookmarkGet', { profileId: currentProfile.id, url: active.url }),
        repository.call('bookmarkList', { profileId: currentProfile.id }),
      ]);
      if (!overlays.bookmarkView.webContents.isDestroyed()) {
        overlays.bookmarkView.webContents.send('app:event', {
          type: 'bookmark-data',
          url: active.url,
          title: saved?.title ?? active.title,
          folderId: saved?.folderId ?? `${currentProfile.id}:bar`,
          folders: list?.folders ?? [],
          isNew: !already,
        });
      }
      overlays.setBookmarkOpen(true, args.anchorRight);
      return { handled: true, value: true };
    }
    default:
      return { handled: false };
  }
}
