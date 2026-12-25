"""Everything about clones: finding or making one, fetching pull requests into it, and reading its commits, diffs and files.

Nothing else runs git to read code. Pull requests are untrusted, and the clone may be yours: git never prompts, never
runs a program the repository configures, and only ever writes objects and refs under refs/gh-tracker/. Agents work in
your clone too, or else in a worktree of gh-tracker's own."""
