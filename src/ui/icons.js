// Original DV-AGENT interface icons. Keep all geometry local and decorative.
const paths={
  back:'<path d="m14 5-7 7 7 7M7 12h14"/>',
  forward:'<path d="m10 5 7 7-7 7M3 12h14"/>',
  chevronLeft:'<path d="m14 6-6 6 6 6"/>',
  chevronRight:'<path d="m10 6 6 6-6 6"/>',
  chevronDown:'<path d="m6 9 6 6 6-6"/>',
  check:'<path d="m5 12 4 4L19 6"/>',
  plus:'<path d="M12 5v14M5 12h14"/>',
  close:'<path d="m6 6 12 12M18 6 6 18"/>',
  minimize:'<path d="M5 12h14"/>',
  maximize:'<rect x="5" y="5" width="14" height="14" rx=".5"/>',
  restore:'<path d="M9 8V4h11v11h-4"/><rect x="4" y="8" width="12" height="12" rx=".5"/>',
  reload:'<path d="M19.5 9a8 8 0 1 0 .1 6M20 4v5h-5"/>',
  stop:'<rect x="6" y="6" width="12" height="12" rx="1"/>',
  search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  zoomIn:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4M8 10.5h5m-2.5-2.5v5"/>',
  globe:'<circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/>',
  settings:'<path d="m9 4 1-2h4l1 2 2 1 2 .1 2 3.5-1 1.9v3l1 1.9-2 3.5-2 .1-2 1-1 2h-4l-1-2-2-1-2-.1-2-3.5 1-1.9v-3L3 8.6l2-3.5L7 5Z"/><circle cx="12" cy="12" r="3.2"/>',
  sparkle:'<path d="M12 3c1.2 5.8 3.2 7.8 9 9-5.8 1.2-7.8 3.2-9 9-1.2-5.8-3.2-7.8-9-9 5.8-1.2 7.8-3.2 9-9Z"/>',
  history:'<path d="M4 8a9 9 0 1 1-1 7M4 3v5h5M12 7v5l3 2"/>',
  compact:'<path d="M8 3h8M8 21h8M12 3v6m-3-3 3 3 3-3M12 21v-6m-3 3 3-3 3 3M5 12h14"/>',
  newChat:'<path d="M12 4H6a3 3 0 0 0-3 3v10a3 3 0 0 0 3 3h10a3 3 0 0 0 3-3v-6M14 4l3-3 5 5-3 3-7 7-5 1 1-5Z"/>',
  pin:'<path d="m15 3 6 6-4 1-4 4 1 3-2 2-7-7 2-2 3 1 4-4ZM8 16l-5 5"/>',
  more:'<circle cx="5" cy="12" r=".8"/><circle cx="12" cy="12" r=".8"/><circle cx="19" cy="12" r=".8"/>',
  trash:'<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v6m4-6v6"/>',
  send:'<path d="m21 3-6.5 18-4-7.5L3 9.5 21 3Zm0 0L10.5 13.5"/>',
  external:'<path d="M13 4h7v7m0-7L9 15M9 4H5a1 1 0 0 0-1 1v14a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4"/>',
  layers:'<path d="m12 3 10 5-10 5L2 8Zm-9 9 9 5 9-5M3 16l9 5 9-5"/>',
  bot:'<rect x="5" y="8" width="14" height="11" rx="3"/><path d="M12 8V5m-3 8h.01m6 0h.01m-5 3h4"/>',
  skill:'<path d="M8 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h3M16 3h3a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-3M12 6l1.5 4.5L18 12l-4.5 1.5L12 18l-1.5-4.5L6 12l4.5-1.5Z"/>',
  plug:'<path d="M9 3v4m6-4v4M6 7h12v3a6 6 0 0 1-12 0Zm6 9v5"/>',
  tool:'<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76Z"/>',
  github:'<path d="M8 20v-3c-4 1-4-2-6-2m14 5v-4c0-1-.3-1.5-1-2 3-.4 5-1.5 5-5 0-1.5-.5-2.5-1.5-3.5 0-1 0-2-.5-3-2 0-3 1-3.5 1.5a13 13 0 0 0-5 0C9 3.5 8 2.5 6 2.5c-.5 1-.5 2-.5 3C4.5 6.5 4 7.5 4 9c0 3.5 2 4.6 5 5-.7.5-1 1-1 2"/>',
  figma:'<path d="M12 3H8a4 4 0 0 0 0 8h4Zm0 8H8a4 4 0 0 0 0 8 4 4 0 0 0 4-4V3h4a4 4 0 0 1 0 8Z"/><circle cx="16" cy="15" r="4"/>',
  moreVertical:'<g fill="currentColor" stroke="none"><circle cx="12" cy="5" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="12" cy="19" r="1.8"/></g>',
  download:'<path d="M12 3v11m0 0-4-4m4 4 4-4M5 14v6h14v-6"/>',
  folder:'<path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  shield:'<path d="M12 3 5 6v6c0 4.5 3 7.8 7 9 4-1.2 7-4.5 7-9V6l-7-3Z"/>',
  key:'<circle cx="8" cy="14.5" r="4"/><path d="M11 11.7 19 4m-3 3 2.5 2.5M14 9l2 2"/>',
  shieldAlert:'<path d="M12 3 5 6v6c0 4.5 3 7.8 7 9 4-1.2 7-4.5 7-9V6l-7-3Z"/><path d="M12 8.5v4.5M12 16h.01"/>',
  dockSide:'<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/><path d="M15 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4Z" fill="currentColor" stroke="none" opacity=".2"/>',
  star:'<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9Z"/>',
  loading:'<path d="M21 12a9 9 0 1 1-9-9"/>',
  copy:'<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  cut:'<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4 8.12 15.88M14.47 14.48 20 20M8.12 8.12 12 12"/>',
  paste:'<rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
  image:'<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="m21 15-5-5L5 20"/>',
  link:'<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
  code:'<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>',
  listChecks:'<path d="m3 7 2 2 4-4M3 17l2 2 4-4M13 6h8M13 12h8M13 18h8"/>'
};
export function icon(name,className=''){
  if(!Object.hasOwn(paths,name))throw new Error(`Unknown icon: ${name}`);
  return `<svg class="svg-icon ${className}" data-icon-name="${name}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${paths[name]}</svg>`;
}
export function mountIcons(root=document){
  root.querySelectorAll('[data-icon]').forEach(element=>{element.outerHTML=icon(element.dataset.icon);});
}
