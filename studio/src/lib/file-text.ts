/**
 * The text of a file whoever wrote it. `file.text()` reads everything as UTF-8, and what an old program or a spreadsheet
 * leaves in the Windows code page loses its «ñ» and its accents. The server does the same (`decode_text` in src/personal_docs.py).
 */
export async function fileText(file: Blob): Promise<string> {
  const raw = new Uint8Array(await file.arrayBuffer());
  if ((raw[0] === 0xff && raw[1] === 0xfe) || (raw[0] === 0xfe && raw[1] === 0xff)) return new TextDecoder(raw[0] === 0xff ? 'utf-16le' : 'utf-16be').decode(raw);
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(raw);
  } catch {
    return new TextDecoder('windows-1252').decode(raw);
  }
}
