const failure = (code: string, message: string, field = 'source') =>
  Object.assign(new Error(message), { code, path: field });

/**
 * Identifies supported image formats (PNG, JPEG, GIF, WebP, SVG) from raw magic bytes.
 */
export function identifyImage(bytes: Buffer): { mimeType: string; extension: string } {
  if (bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) {
    return { mimeType: 'image/png', extension: 'png' };
  }
  if (bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255) {
    return { mimeType: 'image/jpeg', extension: 'jpg' };
  }
  if (/^GIF8[79]a/.test(bytes.toString('ascii', 0, 6))) {
    return { mimeType: 'image/gif', extension: 'gif' };
  }
  if (bytes.toString('ascii', 0, 4) === 'RIFF' && bytes.toString('ascii', 8, 12) === 'WEBP') {
    return { mimeType: 'image/webp', extension: 'webp' };
  }
  const xml = bytes
    .toString('utf8', 0, 65536)
    .replace(/^\uFEFF/, '')
    .replace(/^(?:\s*(?:<\?xml[\s\S]*?\?>|<!--[\s\S]*?-->|<!DOCTYPE\s+svg[^>]*>))+\s*/i, '')
    .trimStart();
  if (/^<svg(?:\s|\/?>)/i.test(xml)) {
    return { mimeType: 'image/svg+xml', extension: 'svg' };
  }
  throw failure('INVALID_IMAGE', '文件不是支持的 PNG、JPEG、GIF、WebP、SVG 图片');
}
