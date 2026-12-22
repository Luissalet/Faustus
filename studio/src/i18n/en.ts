/**
 * English overrides. Keys are the source strings, so English needs no
 * dictionary — except where one English form serves two Spanish ones (a
 * plural that English does not mark), which get a `#`-suffixed key here.
 */
export const en: Record<string, string> = {
  '{n} active#': '{n} active',
  'Quote#text': 'Quote',
  '{n} failed#step': '{n} failed',
  '{n} failed#steps': '{n} failed',
  'Think#step': 'Think',
  'Filter#verb': 'Filter',
  'Keep#night': 'Keep',
  'Coordinator#seat': 'Coordinator',
  'Keep#change': 'Keep',
  'to#hours': 'to',
  'Not tonight#action': 'Not tonight',
  'Plan#loop': 'Plan',
  'Done#loop': 'Done',
  'Reasoning#loop': 'Reasoning',
  'Lap#loop': 'Lap',
  'Code#work': 'Code',
  'Research#work': 'Research',
  'Operations#work': 'Operations',
  'Conversation#work': 'Conversation',
  'Memories#lane': 'Memories',
  '{n} archived.#': '{n} archived.',
  'All#f': 'All',
  'Running#round': 'Running',
  'Completed#round': 'Completed',
  'Failed#round': 'Failed',
  'Interrupted#round': 'Interrupted',
  'Subject#exam': 'Subject',
  'Met#check': 'Met',
  '{n} pinned#': '{n} pinned',
  '{n} written#': '{n} written',
  '{n} read#': '{n} read',
  '{n} hidden#': '{n} hidden',
  'Archive#folder': 'Archive',
  '{n} rejected#': '{n} rejected',
  '{n} published#': '{n} published',
  '{n} selected#': '{n} selected',
  'Published {n}#': 'Published {n}',
  '{n} removed#': '{n} removed',
  '{n} rewritten#': '{n} rewritten',
  // OBJ-25: a research source, feminine in Spanish.
  'verified#source': 'verified',
  // Lote 94 (OBJ-6): the project board reuses plain English words ("Open",
  // "Blocked", "Done", "Duplicate", "Blocks", "Link") that already exist as
  // `t()` keys elsewhere with a different sense (a verb, a different
  // gender) -- tagged so both get their own Spanish row without disturbing
  // each other, while English shows the same plain word either way.
  'Open#issue_status': 'Open',
  'Record#audio': 'Record',
  'Blocked#issue_status': 'Blocked',
  'Done#issue_status': 'Done',
  'Duplicate#issue_status': 'Duplicate',
  'Blocks#issue_link_kind': 'Blocks',
  'Link#issue_link_verb': 'Link',
  'The board is empty#issue_board': 'The board is empty',
  // B1 (CONTRATO_EXCURSOS.md): "N inherited" reads the same in English
  // whether N is 1 or many; Spanish needs "heredado"/"heredados".
  '{n} inherited#': '{n} inherited',
  // Lot T: the reasoning-mode chip (Auto / Rápido / Pensar / A fondo);
  // "Auto" elsewhere reads "Automático" in Spanish.
  'Auto#think_mode': 'Auto',
  'Fast#think_mode': 'Fast',
  'Think#think_mode': 'Think',
  'Deep#think_mode': 'Deep',
  // Reasoning-effort levels: Spanish needs distinct rows (Bajo/Alto/…);
  // English drops the #effort tag so the UI never shows "Low#effort".
  'Off#effort': 'Off',
  'Minimal#effort': 'Minimal',
  'Low#effort': 'Low',
  'Medium#effort': 'Medium',
  'High#effort': 'High',
  'Maximum#effort': 'Maximum',
  'Very high#effort': 'Very high',
  'Ultra#effort': 'Ultra',
  // Ranks of the Agora's agents: Spanish needs its own rows; English drops the tag.
  'Director#rank': 'Director',
  'Lead#rank': 'Lead',
  'Agent#rank': 'Agent',
  'Support#rank': 'Support',
  'Level#effort': 'Level',
  'Follow the mode#effort': 'Follow the mode',
  // Sparks initial-wait setting (distinct from latency stats wording).
  'Initial wait (seconds)#sparks': 'Initial wait (seconds)',
  'Stopped#test_users': 'Stopped',
  'Gives up#test_users': 'Gives up',
  'Medium#severity': 'Medium',
  'new#finding': 'new',
  'working#test_users': 'working',
  'Computer#device': 'Computer',
  'Phone#device': 'Phone',
};
