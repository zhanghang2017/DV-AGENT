import {lookup} from 'node:dns/promises';
import {createServer,request,type IncomingHttpHeaders} from 'node:http';
import {BlockList,connect,isIP} from 'node:net';
import type {Session} from 'electron';

const privateV4=new BlockList();
for(const [address,prefix] of [
  ['0.0.0.0',8],['10.0.0.0',8],['100.64.0.0',10],['127.0.0.0',8],['169.254.0.0',16],
  ['172.16.0.0',12],['192.0.0.0',24],['192.0.2.0',24],['192.168.0.0',16],['198.18.0.0',15],
  ['198.51.100.0',24],['203.0.113.0',24],['224.0.0.0',3]
] as const)privateV4.addSubnet(address,prefix);
const globalV6=new BlockList();
globalV6.addSubnet('2000::',3,'ipv6');
const nonPublicV6=new BlockList();
nonPublicV6.addSubnet('2001::',23,'ipv6');
nonPublicV6.addSubnet('2001:db8::',32,'ipv6');
nonPublicV6.addSubnet('2002::',16,'ipv6');

export function publicResearchAddress(address:string){
  const family=isIP(address);
  if(family===4)return !privateV4.check(address);
  return family===6&&globalV6.check(address,'ipv6')&&!nonPublicV6.check(address,'ipv6');
}

export function researchOrigin(raw:unknown){
  if(typeof raw!=='string'||raw.length>2048)throw new Error('无效的调研网址');
  const url=new URL(raw);
  const host=url.hostname;
  if(!['http:','https:'].includes(url.protocol)||url.username||url.password||url.port||!host.includes('.')
    ||host.endsWith('.')||isIP(host)||/\.(local|localhost|internal|test|invalid|home\.arpa)$/i.test(host)){
    throw new Error('调研仅支持使用标准端口的公开网站');
  }
  return url.origin;
}

async function publicEndpoint(host:string){
  const addresses=await lookup(host,{all:true});
  if(!addresses.length||!addresses.every(({address})=>publicResearchAddress(address))){
    throw new Error('调研来源未解析到公开网络地址');
  }
  return addresses.find(endpoint=>endpoint.family===4)??addresses[0];
}

/** Pins the validated address while preserving Chromium's TLS verification. */
export function startResearchNetwork(session:Session,origins:ReadonlySet<string>){
  const server=createServer();
  const sockets=new Set<ReturnType<typeof connect>>();
  const track=(socket:ReturnType<typeof connect>)=>{
    sockets.add(socket);
    socket.on('error',()=>socket.destroy());
    socket.once('close',()=>sockets.delete(socket));
  };
  server.on('connection',track);
  server.on('request',(incoming,outgoing)=>{
    void (async()=>{
      const url=new URL(incoming.url??'');
      if(url.protocol!=='http:'||!origins.has(researchOrigin(url.href))||!['GET','HEAD'].includes(incoming.method??'')){
        throw new Error('调研请求超出来源范围');
      }
      const endpoint=await publicEndpoint(url.hostname);
      if(outgoing.destroyed)return;
      const headers:IncomingHttpHeaders={...incoming.headers,host:url.host};
      delete headers['proxy-connection'];
      delete headers['proxy-authorization'];
      const upstream=request({hostname:endpoint.address,family:endpoint.family,port:80,path:url.pathname+url.search,method:incoming.method,headers,agent:false},response=>{
        outgoing.writeHead(response.statusCode??502,response.headers);
        response.pipe(outgoing);
      });
      upstream.setTimeout(15_000,()=>upstream.destroy());
      upstream.on('error',()=>{
        if(!outgoing.headersSent)outgoing.writeHead(502);
        outgoing.end();
      });
      outgoing.once('close',()=>upstream.destroy());
      upstream.end();
    })().catch(()=>{if(!outgoing.headersSent)outgoing.writeHead(403);outgoing.end();});
  });
  server.on('connect',(incoming,client,head)=>{
    void (async()=>{
      const authority=incoming.url??'';
      if(!/^[\w.-]+:443$/.test(authority))throw new Error('无效调研连接');
      const url=new URL('https://'+authority);
      if(!origins.has(researchOrigin(url.href)))throw new Error('连接超出已确认来源');
      const endpoint=await publicEndpoint(url.hostname);
      if(client.destroyed)return;
      const upstream=connect({host:endpoint.address,family:endpoint.family,port:443});
      track(upstream);
      upstream.setTimeout(20_000,()=>upstream.destroy());
      upstream.once('connect',()=>{
        if(client.destroyed){upstream.destroy();return;}
        client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
        if(head.length)upstream.write(head);
        client.pipe(upstream).pipe(client);
      });
      upstream.once('close',()=>client.destroy());
      client.once('close',()=>upstream.destroy());
    })().catch(()=>client.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n'));
  });
  server.on('upgrade',(_request,socket)=>socket.destroy());
  const ready=new Promise<void>((resolve,reject)=>{
    server.once('error',reject);
    server.listen(0,'127.0.0.1',()=>{
      const address=server.address();
      if(!address||typeof address==='string'){reject(new Error('无法建立调研网络'));return;}
      void session.setProxy({mode:'fixed_servers',proxyRules:`http://127.0.0.1:${address.port}`,proxyBypassRules:'<-loopback>'}).then(resolve,reject);
    });
  });
  void ready.catch(()=>{});
  return {
    ready,
    close(){
      for(const socket of sockets)socket.destroy();
      server.close();
    },
  };
}
