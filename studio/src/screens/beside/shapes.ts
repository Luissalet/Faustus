/** The form a file is best looked at in, from its name. */
export type Shape = 'prose' | 'code' | 'table' | 'page' | 'picture' | 'pdf' | 'piece';

export function shapeOf(path: string): Shape {
  const ext = (/\.([a-z0-9]+)$/i.exec(path)?.[1] ?? '').toLowerCase();
  if (/^(md|markdown|txt|rst)$/.test(ext)) return 'prose';
  if (/^(csv|tsv)$/.test(ext)) return 'table';
  if (/^(html?|svg)$/.test(ext)) return 'page';
  if (/^(png|jpe?g|gif|webp|bmp|avif|ico)$/.test(ext)) return 'picture';
  if (ext === 'pdf') return 'pdf';
  if (/^(stl|obj|glb|gltf|3mf)$/.test(ext)) return 'piece';
  return 'code';
}
