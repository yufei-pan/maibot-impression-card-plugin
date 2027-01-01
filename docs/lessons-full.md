# Lessons: full entries

Why this project's APIs, formats and agreed behaviours had to change. `lessons.md` has one line per
entry: read that first, and look entries up here by date and name rather than reading this whole. New
entries go last, in the same commit as the change:

```markdown
## YYYY-MM-DD <short name>
- Changed: ...
- Why we had to change: ...
- Original design was wrong because: ...
- Lesson: ...
```

## 2026-12-25 A look-alike spelling is the same name
- Changed: a `target` that is a name is compared without regard to case, full or half width, spaces and
  symbols, and the exact spelling no longer beats another one. `Tom` and `tom` now ask who is meant.
- Why we had to change: a member could take another member's scores by taking the name in a slightly
  different spelling. The model that names people often wrote the newcomer's spelling when it meant
  the other one.
- Original design was wrong because: it read a difference in spelling as a sign of who was meant, while
  the spelling is chosen by the members themselves and retyped by a model.
- Lesson: where anybody can choose the name they are found by, compare names as a reader would take
  them, not character by character, and ask when two people match.

## 2026-12-26 A chat shown to a model names people by account
- Changed: the lines in `{recent_chat}` are built by the plugin from the stored messages, no longer by
  the host's `message.build_readable`. A namesake of the person to score is written as `另一个小明`, the
  person's own lines all carry their newest name, one message is one line, and commands and notices are
  left out.
- Why we had to change: with two people of one name in the chat, the person to score was given what the
  other one had said and done.
- Original design was wrong because: it checked by account whether the person had spoken at all, then
  showed the model lines that carried only names. With a mark in front of the person's own lines and a
  note about it, a model still mixed the two up in 3 of 3 tries; with a different name it did not.
- Lesson: when a model judges one person from a chat, tell people apart by account and write a namesake
  under a different name; a mark beside the same name is not enough, the model goes by the name.

## 2026-12-26 An answer to a model is its next step
- Changed: when a name fits more than one person, the answer says to ask in the chat who is meant and not
  to try another name. "Not found" no longer lists other kinds of names to try.
- Why we had to change: the answer offered the group card or another name, and the model then used a name
  of the person it could see, who was not always the one meant.
- Original design was wrong because: the hint was written for a person who knows who is meant. A model
  takes every hint as a way to finish the task.
- Lesson: when a look-up cannot tell who is meant, say only what leads to the right person (ask in the
  chat, the account number); other things to try get tried, and one of them can be somebody else.

## 2026-12-26 A recount keeps what was collected
- Changed: a refresh leaves a note longer than `size_limit` as it is and only works out the scores again.
  An answer that holds nothing but a new note then counts as no answer.
- Why we had to change: a refresh replaced the whole note with a new, short one. The
  bot can start a refresh by itself, so one call could end a note collected over months.
- Original design was wrong because: refresh is as old as the plugin, when a note was only as long as the
  card shows. Notes were then allowed to grow, and the refresh stayed as it was. The small update, two
  months younger, does leave long ones alone.
- Lesson: an action that works something out again replaces only what it can work out again; text that
  grew bit by bit is changed only by an action that says so.

## 2026-12-31 What a program learned lives outside its code folder
- Changed: a relative `store_path` counts from the data folder the host gives the plugin, no longer from
  the plugin folder, and its default is `affinity.sqlite3`. The first start moves the old file there. A
  setting that still holds the old default means the default.
- Why we had to change: the host treats a plugin folder as replaceable. An uninstall, or an update from a
  ZIP file, deletes it, and every card with it.
- Original design was wrong because: it put the data beside the code, where it was easy to find, without
  asking who else writes or removes that folder. Moving it later cannot help the updates that replace the
  folder before the new version runs; those need a copy by hand.
- Lesson: an install, an update or a removal of the code can replace its whole folder, so keep collected
  data in the folder the host sets apart for it from the first version, and count relative paths in
  settings from there.
