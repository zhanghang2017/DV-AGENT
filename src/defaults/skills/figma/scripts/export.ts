import type {PngToolEffect} from '../../../../desktop/builtin-packages.js';
import {normalizeNodeId,parseLink} from './selection.cjs';

export const exportPng:PngToolEffect={
  prepare(args){
    const {selection,fileUrl}=parseLink(args.url);
    const node=normalizeNodeId(args.nodeId??selection);
    return `下载 Figma PNG · 节点 ${node}\n${fileUrl}`;
  },
  transfer(result){
    const transfer=(result as {structuredContent?:{downloadUrl?:unknown;filename?:unknown;origin?:unknown;transform?:unknown}}|null)?.structuredContent;
    if(typeof transfer?.downloadUrl!=='string'||typeof transfer.filename!=='string'||!/^figma-[\w-]{1,120}\.png$/.test(transfer.filename)){
      throw new Error('Figma 没有返回可下载的 PNG');
    }
    const origin=transfer.origin&&typeof transfer.origin==='object'&&!Array.isArray(transfer.origin)?transfer.origin as Record<string,unknown>:undefined;
    const transform=transfer.transform&&typeof transfer.transform==='object'&&!Array.isArray(transfer.transform)?transfer.transform as Record<string,unknown>:undefined;
    return {url:transfer.downloadUrl,filename:transfer.filename,...(origin?{origin}:{}),...(transform?{transform}:{})};
  }
};
