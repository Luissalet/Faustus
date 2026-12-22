"""Practical exams: an errand in a practice house, marked by what is left in its apps.

    cases/*.json    the errands: what is prepared, what is asked, what must be true at the end, a way to do it and a way to fail
    cases.py        reads and checks them
    house.py        the house: a Hub, a Faustus and the apps on data of their own
    folder.py       a house whose folder is on this machine: its photo, and an app that cannot be opened
    marking.py      reads the apps after the errand and gives the mark
    sitting.py      one errand from end to end
    rounds.py       waits for the model, sums the marks up by subject and compares two rounds
    standin.py      a model that follows the steps of an errand, to see that the way through Faustus is open
    desk.py         the rounds the Dojo keeps: started, stopped, brought from a file and read again

What Faustus says counts only where the errand is to say something. The rest is read from the apps with their own tools, so
a good explanation of work that was not done gets nothing.
"""
