import assert from 'node:assert/strict';
import test from 'node:test';
import {fetchFaviconDataUrl} from '../dist/desktop/tabs.js';

test('fetchFaviconDataUrl fetches http(s) icons, encodes as data URI, and caches',async()=>{
  const cache=new Map();
  let calls=0;
  const bytes=Uint8Array.from([137,80,78,71]);
  const fetcher=async()=>{
    calls++;
    return new Response(bytes,{status:200,headers:{'content-type':'image/png; charset=utf-8'}});
  };
  const first=await fetchFaviconDataUrl('https://example.com/favicon.png',fetcher,cache);
  assert.equal(first,`data:image/png;base64,${Buffer.from(bytes).toString('base64')}`);
  const second=await fetchFaviconDataUrl('https://example.com/favicon.png',fetcher,cache);
  assert.equal(second,first);
  assert.equal(calls,1);
});

test('fetchFaviconDataUrl accepts safe data:image URIs and rejects unsafe or invalid responses',async()=>{
  const cache=new Map();
  const safeData='data:image/png;base64,iVBORw0KGgo=';
  assert.equal(await fetchFaviconDataUrl(safeData,async()=>{throw new Error('should not fetch');},cache),safeData);
  assert.equal(await fetchFaviconDataUrl('file:///C:/icon.png',async()=>new Response(),cache),'');
  assert.equal(await fetchFaviconDataUrl('https://example.com/page',async()=>new Response('<html/>',{status:200,headers:{'content-type':'text/html'}}),cache),'');
  assert.equal(await fetchFaviconDataUrl('https://example.com/huge.png',async()=>new Response(new Uint8Array(300000),{status:200,headers:{'content-type':'image/png'}}),cache),'');
});

test('fetchFaviconDataUrl cancels oversized streams based on their declared or actual size',async()=>{
  const cache=new Map();
  for(const headers of [
    {'content-type':'image/png','content-length':'262145'},
    {'content-type':'image/png'},
    {'content-type':'image/png','content-length':'1'}
  ]){
    let reads=0,cancelled=false;
    const body=new ReadableStream({
      pull(controller){
        reads++;
        assert.ok(reads<=3,'must stop reading at the size limit');
        controller.enqueue(new Uint8Array(128*1024));
      },
      cancel(){cancelled=true;}
    },{highWaterMark:0});
    const result=await fetchFaviconDataUrl('https://example.com/oversized.png',async()=>new Response(body,{headers}),cache);
    assert.equal(result,'');
    assert.equal(cancelled,true);
    assert.equal(reads,headers['content-length']==='262145'?0:3);
    assert.equal(cache.size,0);
  }
});
