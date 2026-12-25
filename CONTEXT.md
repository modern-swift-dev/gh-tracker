# gh-tracker

Shows one person the open GitHub pull requests that need their attention, and lets them act on them.

## Language

**Needs you**:
A pull request in a section that asks something of you, such as Review requested or Checks failing. One that is waiting on others, a draft or snoozed doesn't.
_Avoid_: Pending, actionable

**Newly needs you**:
A pull request that started to **need you**, or that already did and got a comment waiting for you, a review or a review request, or whose checks now fail or that became ready to merge. More commits alone don't count.
_Avoid_: Updated, unread

**Stack**:
Open pull requests of one repository, each based on the branch of the one under it. They merge bottom first.
_Avoid_: Chain, train

**Registered stack**:
A **stack** that GitHub itself knows as one, and merges in one operation. gh-tracker works out the others from the branches, and registers one when you merge it.
_Avoid_: GitHub stack, native stack
