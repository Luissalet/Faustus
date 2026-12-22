const STOP_WORDS: Record<string, string> = {
  complete: 'finished',
  complete_unverified: 'finished unverified',
  rounds: 'ran out of rounds',
  budget: 'ran out of budget',
  stopped: 'stopped',
  error: 'error',
  asked_user: 'asked you',
  awaiting_user: 'Waiting for your answer',
  paused: 'paused',
  cancelled: 'stopped',
  rounds_exhausted: 'ran out of rounds',
  budget_exhausted: 'ran out of budget',
  budget_exceeded: 'ran out of budget',
  completion_budget_exhausted: 'ran out of budget',
  completion_continue: 'goes on by itself',
  plan_coverage_incomplete: 'part of the plan is left',
  intent_nudge_exhausted: 'said it would act and did not',
  canvas_edit_rejections: 'its changes to the canvas were refused',
  provider_tool_format_error: 'the model wrote its tool calls wrong',
};

/** What the checkpoint says of the changes the answer claims. */
export const VERDICT_WORDS: Record<string, string> = {
  proved: 'The changes are the ones it says.',
  partial: 'Part of what it says is backed by the changes.',
  unproved: 'Nothing backs the changes it says.',
  contradicted: 'The changes are not the ones it says.',
  failed: 'The changes are not the ones it says.',
};

/** Stored counts stay intact; a gate pause is not presented as a tool crash. */
export function harnessOutcomeWords(stopReason: string, permissionAnswered = false) {
  const gatePause = stopReason === 'awaiting_user';
  return {
    stop: gatePause && permissionAnswered ? 'Permission answered' : STOP_WORDS[stopReason] ?? stopReason.replace(/_/g, ' '),
    failed: gatePause ? '{n} incomplete' : '{n} failed',
  };
}
