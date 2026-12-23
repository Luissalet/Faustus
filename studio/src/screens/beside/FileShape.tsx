import { Suspense, useMemo } from 'react';
import { Skeleton } from '../../components';
import { parseRows } from '../../lib/fileChanges';
import { locale, t } from '../../i18n';
import { lazyChunk } from '../../shell/lazyChunk';
import { workspaceRawUrl } from '../../adapters/workspace';
import './beside.css';

const Piece = lazyChunk(() => import('./Piece'));
const Preview = lazyChunk(() => import('../../components/Preview'));

const EXT: [RegExp, 'picture' | 'pdf' | 'piece' | 'table' | 'page'][] = [
  [/\.(png|jpe?g|gif|webp|bmp|avif|ico)$/i, 'picture'], [/\.pdf$/i, 'pdf'], [/\.(stl|obj|glb|gltf|3mf)$/i, 'piece'], [/\.(csv|tsv)$/i, 'table'], [/\.(html?|svg)$/i, 'page'],
];
/** The form a file is best looked at in, from its name; null when that is its text. */
export const shapeOf = (path: string) => EXT.find(([ext]) => ext.test(path))?.[1] ?? null;
/** These are served as they are: there is no text to read first. */
export const isBytes = (path: string) => ['picture', 'pdf', 'piece'].includes(shapeOf(path) ?? '');

/** A picture, a PDF, a 3D piece, a table or a page of the working folder, seen as what it is. */
export function FileShape({ workspace, path, revision = '', text }: { workspace: string; path: string; revision?: string; text: string }) {
  const shape = shapeOf(path);
  const url = workspaceRawUrl(workspace, path, revision);
  const name = path.split(/[\\/]/).pop() ?? path;
  if (shape === 'picture') return <img className="fs-file-shape" src={url} alt={name} data-testid="file-picture" />;
  if (shape === 'pdf') return <iframe className="fs-file-shape" src={url} title={name} data-testid="file-pdf" />;
  if (shape === 'piece') return <Suspense fallback={<Skeleton label={t('Opening the piece')} count={4} height="40px" />}><Piece url={url} path={path} /></Suspense>;
  if (shape === 'table') return <Rows text={text} />;
  if (shape === 'page') return <Suspense fallback={null}><div className="fs-file-shape__page"><Preview html={text} title={name} allowScripts /></div></Suspense>;
  return null;
}

function Rows({ text }: { text: string }) {
  const { rows, more } = useMemo(() => parseRows(text), [text]);
  const [head, ...body] = rows;
  if (!head) return <p className="fs-studio__hint">{t('This file is empty.')}</p>;
  return (
    <>
      <div className="fs-rich__tablewrap" tabIndex={0} data-testid="file-table">
        <table className="fs-rich__table">
          <thead><tr>{head.map((cell, i) => <th key={i} scope="col">{cell}</th>)}</tr></thead>
          <tbody>{body.map((row, i) => <tr key={i}>{head.map((_, k) => <td key={k}>{row[k] ?? ''}</td>)}</tr>)}</tbody>
        </table>
      </div>
      {more > 0 && <p className="fs-studio__hint">{t('{n} more rows', { n: more.toLocaleString(locale()) })}</p>}
    </>
  );
}
