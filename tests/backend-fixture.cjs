const mode=process.argv[2];
if(mode==='bad-version'){process.stdout.write('{"v":99,"type":"event","event":"state"}\n');setInterval(()=>{},1000);}
else {
  const readline=require('node:readline');
  readline.createInterface({input:process.stdin}).on('line',line=>{
    const message=JSON.parse(line);
    if(message.method==='never')return;
    const result=message.method==='initialize'?{protocol:2,state:{mcp:[],running:null}}:message.params;
    const frame=Buffer.from(JSON.stringify({v:2,type:'response',id:message.id,result})+'\n');
    const send=()=>{for(const byte of frame)process.stdout.write(Buffer.from([byte]));};
    setTimeout(send,message.params?.delay||0);
  });
}
