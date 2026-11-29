import {crc32} from 'node:zlib';

const PNG_SIGNATURE=Buffer.from([137,80,78,71,13,10,26,10]);
type Phase='signature'|'chunk-header'|'chunk-data'|'chunk-crc'|'end';

export class InvalidPngError extends Error {}

/** Checks PNG chunk boundaries and CRCs without buffering image data. */
export class PngValidator {
  private phase:Phase='signature';
  private readonly field=Buffer.alloc(8);
  private readonly imageHeader=Buffer.alloc(13);
  private fieldBytes=0;
  private chunkType='';
  private remaining=0;
  private checksum=0;
  private sawIdat=false;
  private hasImageData=false;

  push(chunk:Buffer){
    let offset=0;
    while(offset<chunk.length){
      if(this.phase==='end')throw new InvalidPngError('PNG 结束块后仍有数据');
      if(this.phase==='chunk-data'){
        const end=Math.min(chunk.length,offset+this.remaining);
        const data=chunk.subarray(offset,end);
        if(this.chunkType==='IHDR')data.copy(this.imageHeader,this.imageHeader.length-this.remaining);
        this.checksum=crc32(data,this.checksum);
        this.remaining-=data.length;
        offset=end;
        if(!this.remaining)this.phase='chunk-crc';
        continue;
      }
      const fieldSize=this.phase==='chunk-crc'?4:8;
      const end=Math.min(chunk.length,offset+fieldSize-this.fieldBytes);
      this.fieldBytes+=chunk.copy(this.field,this.fieldBytes,offset,end);
      offset=end;
      if(this.fieldBytes===fieldSize){
        this.fieldBytes=0;
        this.readField();
      }
    }
  }

  finish(){
    if(this.phase!=='end')throw new InvalidPngError('PNG 不完整');
  }

  private readField(){
    if(this.phase==='signature'){
    if(!this.field.equals(PNG_SIGNATURE))throw new InvalidPngError('返回的文件不是有效的 PNG');
      this.phase='chunk-header';
    }else if(this.phase==='chunk-header'){
      this.startChunk();
    }else{
    if(this.field.readUInt32BE()!==this.checksum)throw new InvalidPngError('PNG 数据块校验失败');
      if(this.chunkType==='IHDR'&&(!this.imageHeader.readUInt32BE(0)||!this.imageHeader.readUInt32BE(4))){
        throw new InvalidPngError('PNG 图片尺寸无效');
      }
      this.phase=this.chunkType==='IEND'?'end':'chunk-header';
    }
  }

  private startChunk(){
    const length=this.field.readUInt32BE();
    const type=this.field.toString('latin1',4,8);
    if(length>0x7fffffff||!/^[A-Za-z]{4}$/.test(type)){
      throw new InvalidPngError('PNG 数据块无效');
    }
    if((!this.chunkType&&type!=='IHDR')||(type==='IHDR'&&(this.chunkType||length!==this.imageHeader.length))){
      throw new InvalidPngError('PNG 图片头无效');
    }
    if(type==='IDAT'){
      if(this.sawIdat&&this.chunkType!=='IDAT')throw new InvalidPngError('PNG 图像数据块不连续');
      this.sawIdat=true;
      if(length)this.hasImageData=true;
    }
    if(type==='IEND'&&(length||!this.hasImageData)){
      throw new InvalidPngError('PNG 缺少有效的图像数据或结束块');
    }
    this.chunkType=type;
    this.remaining=length;
    this.checksum=crc32(this.field.subarray(4,8));
    this.phase=length?'chunk-data':'chunk-crc';
  }
}
