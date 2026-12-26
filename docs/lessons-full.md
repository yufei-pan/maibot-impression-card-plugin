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
  symbols, and the exact spelling no longer beats another one. `Kes` and `kes` now ask who is meant.
- Why we had to change: a member could take another member's scores by taking the name in a slightly
  different spelling (another case, brackets, full width, one more sign). The model that names people
  often wrote the newcomer's spelling when it meant the other one.
- Original design was wrong because: it read a difference in spelling as a sign of who was meant, while
  the spelling is chosen by the members themselves and retyped by a model.
- Lesson: where anybody can choose the name they are found by, compare names as a reader would take
  them, not character by character, and ask when two people match.
