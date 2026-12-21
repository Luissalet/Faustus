"""Test users: somebody opens an app for the first time, with an errand and no manual.

* ``apps``     prepares a checkout of a family app and runs a throwaway instance of it.
* ``signals``  walks an instance without any model and lists what is broken or hard to use.
* ``errands``  the editable catalogue: what a person would do, and how to tell that it got done.
* ``visitor``  the person: sees the page as somebody would, decides the next step, and leaves a diary.
* ``film``     turns a diary into a short video that ends on the worst snag.
* ``service``  sessions, storage, the nightly round and the piece it leaves for the morning.
"""
