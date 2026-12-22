import { t } from '../i18n';

/**
 * What each app is for, in a few words. The preset's own `purpose` is written
 * for the model, long and exact; a person choosing from a list wants this.
 */
const PURPOSE: Record<string, string> = {
  argus: 'Screen history, now in Talos',
  atlas: 'Files of every project, one copy for all apps',
  babel: 'Exact API docs of the versions a project uses',
  baird: 'HDMI capture, clips and meetings on screen',
  borges: 'Books, articles and papers, with quotes',
  cassandra: 'What is up and what went down, now in Talos',
  cicero: 'Presentations from a brief and its documents',
  coase: 'Company reports with their evidence',
  cookhoard: 'Recipes, weekly menu, pantry and shopping',
  cyrano: 'Dictation, transcripts, subtitles and voice',
  daedalus: '3D models from pictures',
  daguerre: 'Photo library by content, place and date',
  dantzig: 'Schedules and configurations with rules',
  darwin: 'Discoveries and what each app can do',
  diskhoard: 'What fills the disks, now in Talos',
  dorian: 'What you have written about yourself',
  drucker: 'Engagements, proposals and deliverables',
  durer: 'Vector illustration',
  echo: 'Clipboard history, now in Talos',
  funes: 'Desktop and meeting memory, now in Talos',
  galton: 'Model evaluation, now in Pygmalion',
  gamerhoard: 'Video games, time played and wish list',
  gargantua: 'Repositories screen by screen, to read elsewhere',
  gepetto: '3D projects, analysis and jobs',
  gulliver: 'Printable models of any place on Earth',
  gutenberg: 'Page layout and PDF',
  hermes: 'Parcels, trips and prices to watch',
  heron: 'Measured CAD parts and assemblies',
  hoardhub: 'Every app: start, stop and its state',
  homehoard: 'Things at home, warranties and upkeep',
  hyde: 'Conversations in a given voice',
  hypatia: 'Exams: questions, reviews and study plan',
  jobhunter: 'Applications, answers and interviews',
  kafka: 'Invoices, contracts and their deadlines',
  'kinect-hoard': 'Depth cameras and body tracking',
  laplace: 'Exact calculation, now in Nightingale',
  ledger: 'Accounts, budgets and subscriptions',
  links: 'Saved links, videos and their text',
  lumiere: 'Video editing',
  magellan: 'Public sources and what changes in them',
  maxwell: 'Heat and strength of plate parts',
  mercator: 'Listings, sales and customers',
  midas: 'Market research, no trading',
  mopple: 'Knowledge and procedures for the agents',
  nightingale: 'Data tables, charts and quick models',
  nikias: 'Colours for multicolour printing',
  people: 'People, and when you last talked',
  phidias: 'Relief and sculpting for scenery',
  phileas: 'Parcels and trips, now in Hermes',
  platos: 'Silhouettes and reliefs from a picture',
  prometheus: 'The Sparks: models, files and temperature',
  prospero: 'Images, video, music and voices',
  pygmalion: 'Training and evaluation of models',
  scheherazade: 'The state of a story world',
  seurat: 'Voxel models',
  shannon: 'Wiring, sensors and firmware',
  silver: 'Battle simulator, leagues and cups',
  talos: 'Screen, clipboard, disks and services',
  tantalus: 'Restocks and prices, now in Hermes',
  theseus: 'Reverse engineering',
  vitruvius: 'Software workbench: design and code',
  vulcan: '3D library, relief and measured parts',
  writer: 'Manuscripts and interactive fiction',
};

/** The short phrase, or the first sentence of the long one for an app this list does not know. */
export function appPurpose(id: string | null | undefined, purpose = ''): string {
  const known = id ? PURPOSE[id] : undefined;
  if (known) return t(known);
  const said = t(purpose);
  const end = said.search(/[.:;](\s|$)/);
  return end > 12 ? said.slice(0, end) : said;
}
