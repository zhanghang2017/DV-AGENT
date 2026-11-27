const {Server}=require('@modelcontextprotocol/sdk/server/index.js');
const {StdioServerTransport}=require('@modelcontextprotocol/sdk/server/stdio.js');
const {StreamableHTTPServerTransport}=require('@modelcontextprotocol/sdk/server/streamableHttp.js');
const {ListToolsRequestSchema,CallToolRequestSchema}=require('@modelcontextprotocol/sdk/types.js');
function createFixture(){
  const server=new Server({name:'fixture',version:'1.0.0'},{capabilities:{tools:{}}});
  server.setRequestHandler(ListToolsRequestSchema,()=>({tools:[{name:'echo',description:'Echo test text',inputSchema:{type:'object',properties:{text:{type:'string'}},required:['text']}}]}));
  server.setRequestHandler(CallToolRequestSchema,request=>({content:[{type:'text',text:'fixture:'+request.params.arguments.text}]}));return server;
}
module.exports={createFixture};
if(require.main===module){
  const pidIndex=process.argv.indexOf('--pid-file');if(pidIndex>=0)require('node:fs').writeFileSync(process.argv[pidIndex+1],String(process.pid));
  if(process.argv.includes('--http')){
    const {createServer}=require('node:http');const {randomUUID}=require('node:crypto');
    const fixture=createFixture();const transport=new StreamableHTTPServerTransport({sessionIdGenerator:randomUUID});
    fixture.connect(transport).then(()=>{
      const server=createServer(async(req,res)=>{try{let body='';for await(const chunk of req)body+=chunk;await transport.handleRequest(req,res,body?JSON.parse(body):undefined);}catch{if(!res.headersSent)res.writeHead(500);res.end();}});
      server.listen(0,'127.0.0.1',()=>process.stdout.write('http://127.0.0.1:'+server.address().port+'/mcp\n'));
    });
  }else createFixture().connect(new StdioServerTransport());
}
