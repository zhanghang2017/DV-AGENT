export type SearchEngineId = 'bing' | 'google' | 'baidu' | 'duckduckgo' | 'custom';

export const SEARCH_ENGINES: Record<Exclude<SearchEngineId, 'custom'>, { name: string; template: string }> = {
  bing: { name: 'Bing', template: 'https://www.bing.com/search?q={query}' },
  google: { name: 'Google', template: 'https://www.google.com/search?q={query}' },
  baidu: { name: '百度', template: 'https://www.baidu.com/s?wd={query}' },
  duckduckgo: { name: 'DuckDuckGo', template: 'https://duckduckgo.com/?q={query}' },
};

let currentEngine: SearchEngineId = 'bing';
let customTemplate = '';

export function configureSearchEngine(engine: string, customUrl = '') {
  currentEngine = (engine in SEARCH_ENGINES || engine === 'custom' ? engine : 'bing') as SearchEngineId;
  customTemplate = typeof customUrl === 'string' ? customUrl.trim() : '';
}

export function currentSearchEngine(): { engine: SearchEngineId; customUrl: string } {
  return { engine: currentEngine, customUrl: customTemplate };
}

export function searchURL(query: string, engineOverride?: SearchEngineId) {
  const engine = engineOverride ?? currentEngine;
  const encoded = encodeURIComponent(query);
  if (engine === 'custom' && customTemplate.includes('{query}')) {
    return customTemplate.replaceAll('{query}', encoded);
  }
  const tpl = SEARCH_ENGINES[engine === 'custom' ? 'bing' : engine].template;
  return tpl.replaceAll('{query}', encoded);
}
