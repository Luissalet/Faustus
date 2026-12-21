# Research tool argument types

`manage_research` rejects non-string values for `action`, `id`, `session_id`,
`research_id` and `search` before accessing saved reports. It returns
`error_code: invalid_arguments`, `exit_code: 1` and the offending field name.
Lists, objects, booleans and numbers are not coerced into actions or report IDs.
The user can correct the argument in the next normal chat turn.

Existing default listing for omitted, empty or null optional values is preserved.
Valid list, read and delete operations retain their existing permissions and
effects. This validation does not change approval policy, ownership handling or
the behavior of unknown textual actions and malformed JSON.
