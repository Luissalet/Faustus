import { t } from '../i18n';

const ruleReasons: Record<string, () => string> = {
  'fs.rm_root': () => t('This can delete files recursively from a root or system directory.'),
  'fs.rm_force_recursive': () => t('This can delete a directory and its contents without prompting.'),
  'fs.rm_recursive': () => t('This can delete a directory and its contents recursively.'),
  'fs.rm_plain': () => t('This can delete the specified files.'),
  'fs.rmdir_subtree': () => t('This can remove a directory tree or its parent directories.'),
  'fs.rmdir_plain': () => t('This can remove the specified directory.'),
  'fs.del_force': () => t('This can delete files recursively, without prompting or even when read-only.'),
  'fs.del_plain': () => t('This can delete files matching the given names or patterns.'),
  'fs.rd_subtree': () => t('This can remove a directory tree and all its contents.'),
  'fs.remove_item_recurse_force': () => t('This can delete items and their contents, including hidden or read-only items.'),
  'fs.remove_item': () => t('This can delete the specified items.'),
  'fs.rmtree': () => t('This can delete an entire directory tree.'),
  'fs.os_remove': () => t('This can delete a file or remove a link.'),
  'fs.find_delete': () => t('This can delete files or directories found by the search.'),
  'fs.mv_devnull': () => t('This can discard data by moving it to the null device.'),
  'git.reset_hard': () => t('This can discard changes in tracked files and the staging area.'),
  'git.clean_force': () => t('This can delete untracked files from the working tree.'),
  'git.push_force': () => t('This can overwrite history in the remote repository.'),
  'git.branch_force_delete': () => t('This can delete a local branch with unmerged commits.'),
  'git.checkout_discard': () => t('This can discard local changes in tracked files.'),
  'git.stash_drop': () => t('This can delete one or more sets of temporarily saved changes.'),
  'git.filter_branch': () => t('This can rewrite repository history.'),
  'git.update_ref_delete': () => t('This can delete a reference from the repository.'),
  'git.reflog_expire': () => t('This can remove the record that makes dropped commits recoverable.'),
  'git.gc_prune_now': () => t('This can permanently delete commits and objects that nothing references.'),
  'db.drop_object': () => t('This can remove a database, schema, or table and its data.'),
  'db.truncate': () => t('This can remove all rows from a table.'),
  'db.delete_without_where': () => t('This can delete every row because the statement has no filter.'),
  'db.delete_with_where': () => t('This can delete rows that match the filter.'),
  'containers.docker_prune_all_volumes': () => t('This can remove unused resources including volumes that store data.'),
  'containers.docker_prune': () => t('This can remove unused container resources.'),
  'containers.docker_rm_force': () => t('This can forcibly remove containers, including running ones.'),
  'containers.kubectl_delete_all': () => t('This can delete resources in bulk or in an explicitly selected namespace.'),
  'containers.kubectl_delete': () => t('This can delete the specified cluster resources.'),
  'containers.compose_down_volumes': () => t('This can stop the services and remove volumes that store their data.'),
  'system.mkfs': () => t('This can create a filesystem and overwrite existing data on the target device.'),
  'system.dd_device': () => t('This can write directly to a device and overwrite its data.'),
  'system.format_drive': () => t('This can format the drive and erase its data.'),
  'system.fork_bomb': () => t('This pattern can start processes repeatedly and exhaust system resources.'),
  'system.shutdown': () => t('This can shut down or restart the system.'),
  'system.stop_computer': () => t('This can shut down or restart the targeted computer.'),
  'system.chmod_777_root': () => t('This can grant everyone full permissions recursively from the system root.'),
  'system.chmod_recursive': () => t('This can change permissions or ownership throughout a directory tree.'),
  'system.reg_delete': () => t('This can delete registry keys or values.'),
  'system.set_execution_policy': () => t('This can change the policy for running scripts.'),
  'system.taskkill_force': () => t('This can force processes to stop without shutting them down normally.'),
  'system.kill_9': () => t('This can terminate processes immediately without letting them clean up.'),
};

const tiers: Record<string, () => string> = {
  SAFE: () => t('Safe'),
  CAUTION: () => t('Caution'),
  DANGEROUS: () => t('Dangerous'),
  CRITICAL: () => t('Critical'),
};

const unclassifiedReasons: Record<string, () => string> = {
  'the classification budget ran out': () => t('The time limit for classification was reached.'),
  'the classifier failed': () => t('The classifier failed.'),
  'the guard could not finish': () => t('The guard could not finish classifying the command.'),
  'the guard itself failed': () => t('The command guard failed.'),
};

const MATCHED = /^Destructive command \(tier (SAFE|CAUTION|DANGEROUS|CRITICAL), rule ([\w]+\.[\w]+)\): (.+) matched in this '([\w]+)' command\. Destructive commands are confirmed separately \(agent_command_guard_mode=enforce\); approve this exact command to run it, or allowlist the pattern under \/api\/command-guard\/allowlist\.$/;
const UNCLASSIFIED = /^Unclassified command: ([a-z ]+), so the guard cannot vouch for this '[\w]+' call\. In enforce mode an unclassified command is treated as destructive rather than as safe\. Approve this exact command to run it, or allowlist the pattern under \/api\/command-guard\/allowlist\.$/;
const GUARD_FAILED = 'Unclassified command: the command guard itself failed, so it cannot vouch for this call. In enforce mode an unclassified command is treated as destructive rather than as safe. Approve this exact command to run it, or allowlist the pattern under /api/command-guard/allowlist.';
const QUESTION_PREFIX = 'Run this destructive command? ';

/** Pending approvals in saved chats carry the same English wire text as live cards. */
export function commandGuardCardText(question: string, description?: string) {
  const fallback = { question: t(question), description: description ? t(description) : undefined };
  if (!description || !question.startsWith(QUESTION_PREFIX) || !question.endsWith(` — ${description}`)) {
    return fallback;
  }

  const command = question.slice(QUESTION_PREFIX.length, -(description.length + 3));
  const prompt = t('Run this destructive command? {command}', { command });
  const confirmation = t('Approve this exact command to run it. You can also add the pattern to the command guard allowlist.');
  const matched = description.match(MATCHED);
  if (matched) {
    const [, tier, rule, match, tool] = matched;
    const risk = Object.hasOwn(ruleReasons, rule) ? ruleReasons[rule]() : '';
    return {
      question: prompt,
      description: [
        t('Tier {tier} · Rule {rule}', { tier: tiers[tier](), rule }) + '.',
        risk,
        t('The pattern matched {match} in the {tool} command.', { match, tool }),
        t('The command guard requires a separate confirmation.'),
        confirmation,
      ].filter(Boolean).join(' '),
    };
  }

  const cause = description === GUARD_FAILED
    ? 'the guard itself failed'
    : description.match(UNCLASSIFIED)?.[1];
  if (!cause || !Object.hasOwn(unclassifiedReasons, cause)) return fallback;
  return {
    question: prompt,
    description: [
      t('Unclassified command') + '.',
      unclassifiedReasons[cause](),
      t('In enforce mode, commands without a classification require confirmation.'),
      confirmation,
    ].join(' '),
  };
}
