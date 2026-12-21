"""The night turn: what was left half done, finished by the morning.

Between two times of the night (01:30 and 07:30 unless changed) Faustus looks at what the person left unfinished,
chooses up to three things it can finish alone and check, and makes each one as a piece: a document completed, a
draft written, a reply that never came. Nothing of theirs is changed: a piece lives apart until it is kept.

    sources  -> candidates (chats, documents, notes, assignments, family things, deadlines, marks)
    choose   -> score, discard, vary; the model says what is missing when it can
    make     -> brief, draft, own checks, reread against the brief, corrections; a piece that does not pass is not delivered
    targets  -> keep (apply it where it belongs), discard (a short lesson), continue (carry on in a chat), undo
    shift    -> the clock: window, giving way to the person, budget, the morning event
    offers   -> one suggestion a day that joins two things and asks for a conversion

`src/night_shift.py` is the queue of tasks somebody writes by hand; this package decides by itself what to do.
"""
