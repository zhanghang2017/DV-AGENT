import {bounded} from './control.js';

/** Chromium's decoder supports GIF/WebP as well as PNG/JPEG; no page navigation. */
export async function decodeChatImage(page:{executeJavaScript(code:string):Promise<any>},bytes:Buffer){
  const encoded=JSON.stringify(bytes.toString('base64'));
  const result=await bounded(page.executeJavaScript(`(async()=>{
    let bitmap;
    try{
      const raw=atob(${encoded}),bytes=Uint8Array.from(raw,c=>c.charCodeAt(0));
      bitmap=await createImageBitmap(new Blob([bytes]));
      const width=bitmap.width,height=bitmap.height;
      if(width*height>64*1024*1024)throw new Error('图片像素过大，请缩小后重试');
      const scale=Math.min(1,2048/Math.max(width,height));
      const canvas=document.createElement('canvas');
      canvas.width=Math.max(1,Math.round(width*scale));canvas.height=Math.max(1,Math.round(height*scale));
      const context=canvas.getContext('2d');context.drawImage(bitmap,0,0,canvas.width,canvas.height);
      const png=canvas.toDataURL('image/png').split(',')[1];
      const thumb=document.createElement('canvas'),thumbScale=Math.min(1,320/Math.max(canvas.width,canvas.height));
      thumb.width=Math.max(1,Math.round(canvas.width*thumbScale));thumb.height=Math.max(1,Math.round(canvas.height*thumbScale));
      thumb.getContext('2d').drawImage(canvas,0,0,thumb.width,thumb.height);
      return {png,thumbnail:thumb.toDataURL('image/png').split(',')[1],width,height,modelWidth:canvas.width,modelHeight:canvas.height};
    }catch(error){throw new Error(error.message?.includes('像素过大')?error.message:'图片损坏或无法解码');}
    finally{bitmap?.close();}
  })()`),new AbortController().signal,30000);
  return {...result,png:Buffer.from(result.png,'base64'),thumbnail:Buffer.from(result.thumbnail,'base64')};
}
