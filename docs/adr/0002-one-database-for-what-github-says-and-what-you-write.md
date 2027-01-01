# One database for what GitHub says and what you write

What GitHub says used to be cached in `build/`, which can be deleted, and your drafts kept in `drafts/`, which can't be downloaded again. Both now go in one SQLite database, `data/ghtracker.db`, with your snoozes and what the notifications have already told. There is then one way to save something, and what changes together is saved together.

## Considered options

- **JSON files**, as we did. Each draft was on its own, so a damaged file hid nothing else, and deleting the cache was safe. But one changed issue rewrote a file of several megabytes, and each new thing to save needed its own rules.
- **A database for what GitHub says, files for the rest.** The cache could still be thrown away at any time, but there would be two ways to save something.
- **One database**, chosen.

## Consequences

- **The database is never thrown away to solve a problem.** `make clean` leaves it alone, and a change of its tables has to bring your drafts and snoozes along. Only what GitHub says can be dropped and read again.
- **A database that can't be opened stops the server,** whether it is damaged or comes from a newer version. It says which file and leaves it as it is: starting without it would hide what you wrote.
- **Each checkout has its own,** so that trying out a change in another worktree can't upgrade the one you use.
- **Only reading works offline.** What you write is kept as a draft, and never sent later by itself: see [ADR 0001](0001-a-lost-answer-is-not-a-refusal.md).
