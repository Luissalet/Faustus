---
name: errands-across-apps
description: Carry out one request that touches several of the person's own apps (papers, accounts, people, recipes, house, readings, presentations, projects) from the first look to what is left in each. Use when a request names more than one of them, when a figure or a date has to travel from one app to another, or when a thing is mentioned without saying where it is ("me mudo", "he comprado", "después de la reunión", "prepárame el viaje").
version: 1.1.0
tags: [family, apps, errands, encargos, papeles, cuentas, hoards]
category: productivity
status: published
source: imported
---

## When to Use

One request, several apps: something bought, a move, a trip, a meeting, a talk, a paper that has consequences elsewhere. For a single change in one app the tools are enough.

## Procedure

1. **Write down what is asked, one line per result, with the app that keeps it and what it needs from the others.** "Pon al fontanero en mi agenda" needs the invoice that names them; the reminder needs the date on that same invoice. What gives data goes first; what depends on nothing can go in the same round.
2. **Find the thing and read it whole.** `hub_find` with what the person said or two or three words of its own, then the app's tool that reads it: the passage that comes with each result says why it is there, not all it says. If two match, look at what each says inside (street, date, amount, person) and take the one the request describes. If nothing matches, try another word the paper itself would use before saying it is not there.
3. **Compare what the apps say.** The same fact is often in two places, and they do not always agree. If they differ, use the one that holds (what was signed, the most recent) and say both.
4. **Write each result where it belongs, with what you read.** Names, dates and amounts are copied from the tool result, not remembered. A date "a week before" is worked out from the date that holds. What you made in one step is named by the address it returned.
5. **Check in the apps, not in your own words.** Read back each thing you wrote. An answer without an error is not yet the thing in its place: a conversion can come out with one slide, an entry can land in another account. Finish it or say so.
6. **Answer by place.** What is where, what did not match and which one you used, what is not done and why. If one part cannot be done, the others still are.

Three errands and why they went that way:

**"He pedido una mesa a Muebles Ría, 240 €, llega el 9. Apúntalo y avísame la víspera."** Three results: the expense (accounts), the paper (there is none yet: the message is all there is, so it is not invented) and a reminder on the 8th. No step needs another, so `add_entry` and the reminder go together. `search_entries` "Ría" first showed a charge of 240 € from yesterday: the bank had already brought it. So no second entry; the answer says that it was there and that the reminder is set.

**"Haz una presentación con lo que guardé de las abejas y pon a Lucía de contacto."** `hub_find` "abejas" gives two pages and a book. Both pages are about bees, but only one names Lucía, and the request says "lo que guardé": both go in. `hub_convert` the first into a presentation, `into` with the second. It came out with two slides for nine paragraphs, so the points that were missing were added. Lucía's phone was in her record, not in the pages: `get_person`, and onto the last slide.

**"Cambia la cita del taller al jueves y díselo a mi hermano."** The date is in the calendar; the message goes out of the house. First the date, read back. Then the message is left written for the person to send, because sending cannot be taken back and they did not see the words. The answer gives both and says that the message has not gone.

## Pitfalls

- Starting to write with the first match, before reading it.
- Doing the easy half and telling the whole. Count the results against the list of step 1.
- Rewriting something from memory to "leave it as it was": undo it with the tool that undoes.
- Putting a thing in a second app because the first was closed. Open it, or say it could not be opened.
- Asking what the apps already answer. Ask only when two readings lead to different results that cannot be undone.

## Verification

- Every result of step 1 has a tool result behind it that shows it in its app, or a line in the answer saying it is missing.
- Every name, date and amount in the answer is in something read in this turn.
