import { t } from './index';

/**
 * Ids that the server sends and a person reads: where a state came from, what is being compared, how far a turn goes.
 * An id without a name here is shown as it came.
 */
const NAMES: Record<string, string> = {
  approvals: 'Approvals',
  artifacts: 'Files made#source',
  connections: 'Connections',
  council: 'Deliberations#source',
  hardware: 'This computer#source',
  models: 'Models',
  objectives: 'Objectives',
  runs: 'Runs#source',
  services: 'Services',
  sessions: 'Chats',
  workspace: 'Work folder#source',
  code: 'Code#thing',
  document: 'Document',
  image: 'Image',
  video: 'Video#thing',
  audio: 'Audio#thing',
  workflow: 'Workflow',
  skill: 'Skill',
  state: 'State',
  binary: 'Any file#thing',
  literal: 'To the letter#depth',
  professional: 'Professional#depth',
  greedy: 'Going further#depth',
  maximalist: 'As far as it goes#depth',
};

export const plainName = (id: string): string => (NAMES[id] ? t(NAMES[id]) : id);
