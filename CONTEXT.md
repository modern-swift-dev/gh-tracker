# gh-tracker

Shows one person the open GitHub pull requests and issues that need their attention, and lets them act on them.

## Language

**Needs you**:
A pull request or an issue in a section that asks something of you, such as Review requested or Checks failing. One that is waiting on others, a draft, snoozed, a review request gone quiet or a pull request nobody has picked up doesn't.
_Avoid_: Pending, actionable

**Needs you view**:
The first of the views, which gathers everything that **needs you**, each once and nothing else: what **others wait for you** on, longest wait first, then what is **yours to move on**, then what is to triage.
_Avoid_: Inbox, dashboard, to-do list

**Others wait for you**:
Of what **needs you**, what somebody asked or said and waits for an answer to: a review request, a reply, new commits since your review, or a comment. The wait counts from then.
_Avoid_: Blocking others, urgent

**Yours to move on**:
What **needs you** where nobody is waiting, but the next step is yours, such as merging, rebasing or working on an issue.
_Avoid_: Backlog

**Newly needs you**:
A pull request or an issue that started to **need you**, or that already did and got a comment waiting for you. So is a pull request that got a review or a review request, whose checks now fail or that became ready to merge, an issue that is no longer **blocked**, and what you **snoozed** until a time that came. More commits alone don't count.
_Avoid_: Updated, unread

**Snoozed**:
A pull request or an issue that **needed you** and that you set aside. It comes back once something is new for you, or at the time you picked, whichever is first. Back at its time, it **newly needs you**.
_Avoid_: Muted, hidden, postponed

**Stack**:
Open pull requests of one repository, each based on the branch of the one under it. They merge bottom first.
_Avoid_: Chain, train

**Registered stack**:
A **stack** that GitHub itself knows as one, and merges in one operation. gh-tracker works out the others from the branches, and registers one when you merge it.
_Avoid_: GitHub stack, native stack

**Followed repository**:
One whose every open issue is on the page. You choose them. Until you say otherwise of one, you follow it when you administer it. Elsewhere, only the issues that involve you are.
_Avoid_: Your repository, watched repository

**Triage label**:
Any label of a repository that you gave a **meaning**, or one of the six names that have one everywhere until you do: `needs-triage`, `needs-info`, `ready-for-human`, `ready-for-agent`, `wontfix` and `delayed`. An issue without one hasn't been triaged.
_Avoid_: Status, state

**Meaning**:
What a **triage label** says of who an issue waits for: needs triage, delayed, needs information, won't be done, ready for a person, ready for an agent, or **triaged**. Several labels of a repository can have the same one.
_Avoid_: Role, category, mapping

**Triaged**:
The **meaning** of a label that says somebody has looked at an issue, and nothing of what comes next. It comes after every other one.
_Avoid_: Accepted, reviewed

**Status**:
Where an issue stands according to GitHub itself, such as Backlog, In progress or Done. It is open or closed, so setting one can close or reopen the issue. GitHub moves it too, such as to In review when a pull request is linked. It is not a **triage label**: it doesn't say who the issue waits for, and decides no section.
_Avoid_: State, column, stage

**Blocked**:
An issue that GitHub says another open issue blocks. A pull request that can't be merged isn't called that.
_Avoid_: Stuck, on hold

**Parent issue**:
An issue with sub-issues on GitHub. While one of its open sub-issues is on the page, it is only the header of their group, unless it waits for your answer.
_Avoid_: Epic, spec

**Fetch**:
Reading from GitHub what changed in what the page shows. What it can't read stays as last read.
_Avoid_: Sync, refresh, download

**Full read**:
A **fetch** that reads every open issue of **followed repositories** again, changed or not, as GitHub doesn't say of everything that it changed. The **Refresh** button asks for one.
_Avoid_: Full sync, resync

**Saved copy**:
What GitHub last said of an issue or a pull request, shown with its age when GitHub can't be asked. What you wrote and haven't sent is a draft, not that.
_Avoid_: Cache, offline version
