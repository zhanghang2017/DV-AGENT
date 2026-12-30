import type {PngToolEffect,PngTransferItem} from '../../../../desktop/builtin-packages.js';
import {normalizeNodeId,parseLink} from './selection.cjs';

function normalizeTransferItem(raw:unknown):PngTransferItem{
  const transfer=(raw&&typeof raw==='object'&&!Array.isArray(raw))?raw as Record<string,unknown>:null;
  if(typeof transfer?.downloadUrl!=='string'||typeof transfer.filename!=='string'||!/^figma-[\w-]{1,120}\.png$/.test(transfer.filename)){
    throw new Error('Figma 没有返回可下载的 PNG');
  }
  const origin=transfer.origin&&typeof transfer.origin==='object'&&!Array.isArray(transfer.origin)?transfer.origin as Record<string,unknown>:undefined;
  const transform=transfer.transform&&typeof transfer.transform==='object'&&!Array.isArray(transfer.transform)?transfer.transform as Record<string,unknown>:undefined;
  const sourceKey=typeof transfer.sourceKey==='string'&&transfer.sourceKey.trim()?transfer.sourceKey.trim():undefined;
  const nodeId=typeof transfer.nodeId==='string'&&transfer.nodeId.trim()?transfer.nodeId.trim():undefined;
  const purpose=typeof transfer.purpose==='string'&&transfer.purpose.trim()?transfer.purpose.trim():'asset';
  const isReference=transfer.isReference===true;
  return {
    url:transfer.downloadUrl,
    filename:transfer.filename,
    ...(origin?{origin}:{}),
    ...(transform?{transform}:{}),
    ...(sourceKey?{sourceKey}:{}),
    ...(nodeId?{nodeId}:{}),
    purpose,
    isReference,
  };
}

export const exportPng:PngToolEffect={
  defaultSaveTo:'resource',
  prepare(args){
    const {selection,fileUrl}=parseLink(args.url);
    if(Array.isArray(args.nodeIds)&&args.nodeIds.length>0){
      if(args.nodeIds.length>12)throw new Error('单次最多批量导出 12 个节点');
      const nodes=args.nodeIds.map(id=>normalizeNodeId(id));
      return `批量导出 Figma PNG · ${nodes.length} 个节点（${nodes.join(', ')}）\n${fileUrl}`;
    }
    const node=normalizeNodeId(args.nodeId??selection);
    return `下载 Figma PNG · 节点 ${node}\n${fileUrl}`;
  },
  transfer(result){
    const sc=(result as {structuredContent?:Record<string,unknown>}|null)?.structuredContent;
    if(!sc||typeof sc!=='object'||Array.isArray(sc)){
      throw new Error('Figma 没有返回可下载的 PNG');
    }
    const saveTo=sc.saveTo==='downloads'?'downloads':(sc.saveTo==='resource'?'resource':undefined);
    if(Array.isArray(sc.items)&&sc.items.length>0){
      return {
        items:sc.items.map(normalizeTransferItem),
        ...(saveTo?{saveTo}:{}),
      };
    }
    return {
      ...normalizeTransferItem(sc),
      ...(saveTo?{saveTo}:{}),
    };
  }
};
