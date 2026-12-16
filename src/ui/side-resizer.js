export const DEFAULT_SIDE_WIDTH = 480;
export const MIN_SIDE_WIDTH = 340;
export const MAX_SIDE_WIDTH = 840;
export const MIN_WORKSPACE_WIDTH = 320;
export const SASH_WIDTH = 3;
const SIDE_WIDTH_KEY = 'dv.sideWidth.v2';

export function clampSideWidth(width) {
  const raw = Number.isFinite(width) ? Math.round(width) : DEFAULT_SIDE_WIDTH;
  const maxWidth = Math.min(MAX_SIDE_WIDTH, Math.max(MIN_SIDE_WIDTH, window.innerWidth - MIN_WORKSPACE_WIDTH - SASH_WIDTH));
  return Math.max(MIN_SIDE_WIDTH, Math.min(maxWidth, raw));
}

function readSavedSideWidth() {
  const raw = Number(localStorage.getItem(SIDE_WIDTH_KEY));
  return Number.isFinite(raw) && raw >= MIN_SIDE_WIDTH ? raw : DEFAULT_SIDE_WIDTH;
}

export function createSideResizer({ $, isAiFloat, act, api }) {
  let sideWidth = readSavedSideWidth();
  let sideDragging = false;

  function applySideWidth(width, { sync = false, commit = false, save = false } = {}) {
    if (isAiFloat) return;
    const clamped = clampSideWidth(width);
    document.documentElement.style.setProperty('--ai-panel-width', `${clamped}px`);
    if (save) {
      sideWidth = clamped;
      localStorage.setItem(SIDE_WIDTH_KEY, String(clamped));
    }
    if (sync) void act('side.resize', { width: clamped, commit });
    return clamped;
  }

  if (!isAiFloat) applySideWidth(sideWidth);

  const sideResizer = $('ai-panel-resizer');
  if (sideResizer && !isAiFloat) {
    let sideDrag = null;
    let resizing = false;
    let queuedWidth = null;
    const flushResize = () => {
      if (resizing || queuedWidth === null || !sideDrag) return;
      const width = queuedWidth;
      queuedWidth = null;
      resizing = true;
      void api
        .invoke('side.resize', { width })
        .then((effective) => {
          if (sideDrag && Number.isFinite(effective)) applySideWidth(effective);
        })
        .catch(() => {})
        .finally(() => {
          resizing = false;
          if (queuedWidth !== null && sideDrag) flushResize();
        });
    };
    const endDrag = (cancel = false) => {
      if (!sideDrag) return;
      const { pointerId, startWidth, currentWidth } = sideDrag;
      sideDrag = null;
      sideDragging = false;
      queuedWidth = null;
      document.body.classList.remove('ai-resizing');
      try {
        sideResizer.releasePointerCapture(pointerId);
      } catch {}
      const finalWidth = cancel ? startWidth : currentWidth;
      applySideWidth(finalWidth, { save: !cancel });
      void act('side.resize.end', { width: finalWidth, cancel });
    };
    sideResizer.addEventListener('pointerdown', (event) => {
      if (event.button !== 0 || $('ai-panel').hidden) return;
      event.preventDefault();
      const currentWidth = Math.round($('ai-panel').getBoundingClientRect().width) || clampSideWidth(sideWidth);
      sideDragging = true;
      sideDrag = { pointerId: event.pointerId, startX: event.clientX, startWidth: currentWidth, currentWidth };
      document.body.classList.add('ai-resizing');
      try {
        sideResizer.setPointerCapture(event.pointerId);
      } catch {}
      void act('side.resize.start', { startScreenX: event.screenX, startWidth: currentWidth });
    });
    sideResizer.addEventListener('pointermove', (event) => {
      if (!sideDrag || event.pointerId !== sideDrag.pointerId) return;
      const next = clampSideWidth(sideDrag.startWidth + (sideDrag.startX - event.clientX));
      sideDrag.currentWidth = next;
      queuedWidth = next;
      flushResize();
    });
    sideResizer.addEventListener('pointerup', (event) => {
      if (sideDrag && event.pointerId === sideDrag.pointerId) endDrag(false);
    });
    sideResizer.addEventListener('pointercancel', (event) => {
      if (sideDrag && event.pointerId === sideDrag.pointerId) endDrag(true);
    });
    sideResizer.addEventListener('dblclick', () => {
      applySideWidth(DEFAULT_SIDE_WIDTH, { sync: true, commit: true, save: true });
    });
    sideResizer.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && sideDrag) {
        event.preventDefault();
        endDrag(true);
        return;
      }
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      event.preventDefault();
      const delta = event.key === 'ArrowLeft' ? 20 : -20;
      applySideWidth((sideWidth || DEFAULT_SIDE_WIDTH) + delta, { sync: true, commit: true, save: true });
    });
    window.addEventListener('resize', () => {
      if (!sideDragging) applySideWidth(sideWidth);
    });
  }

  return {
    getWidth: () => sideWidth,
    setDragging: (val) => {
      sideDragging = val;
    },
    applySideWidth,
    syncInitial: () => {
      if (!isAiFloat && sideWidth !== DEFAULT_SIDE_WIDTH) void act('side.resize', { width: clampSideWidth(sideWidth) });
    },
  };
}
