/**
 * The identity of what is being written in a text box.
 *
 * Two messages can have the same words, so "is this still the text I sent?"
 * cannot be answered by comparing text: someone who deletes a message while it
 * is being confirmed and types it again wrote a second one. Every edit that
 * changes the text starts a new composition with its own id. A send captures
 * the id and, when the server confirms, clears the box only if that same
 * composition is still in it.
 */
const seed = Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
let count = 0;

export const newCompositionId = (): string => `${seed}-${(count += 1)}`;

export class Composition {
  text: string;
  id: string;

  constructor(text = '', id = newCompositionId()) {
    this.text = text;
    this.id = id;
  }

  /** The text after an edit. The same text again is not an edit. */
  edit(text: string): void {
    if (text === this.text) return;
    this.text = text;
    this.id = newCompositionId();
  }

  /** Another draft takes the box (a conversation switch): a new identity even
   *  when the words match, unless the caller knows which one it is. */
  load(text: string, id = newCompositionId()): void {
    this.text = text;
    this.id = id;
  }
}

/** A state setter's argument: the next text, or how to get it from the last. */
export type TextUpdate = string | ((current: string) => string);
export const nextText = (update: TextUpdate, current: string): string =>
  (typeof update === 'function' ? update(current) : update);
