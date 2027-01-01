# A lost answer is not a refusal

GitHub can accept a write and lose its answer, on a timeout for example. We used to call that a refusal, so sending again posted a review twice. Every write now ends in one of three ways: it returns when it was done, raises `Refused` when GitHub said no, or raises `Unanswered` when nobody knows. After a lost answer, gh-tracker looks on GitHub for what it sent, and counts it as done if it is there.

## Considered options

- **Treat every error as a failure**, as we did. It is simpler, but it invites you to do again what was already done, for everybody to see.
- **Send again by itself.** GitHub's writes have nothing that would make it ignore the second one, so this posts twice without even asking.
- **Look, then ask you**, chosen. It costs a few more requests, and some patience from you when GitHub is slow to show what it took.

## Consequences

- **Not found doesn't mean not done.** The page never says that it failed. It keeps what you wrote, tells you to look on GitHub, and lets you send again.
- **Not reaching GitHub at all is the one failure without a refusal that is known not to be done.** `gh` then says that it couldn't connect, so nothing was sent: the write raises `Unreached`, a kind of `Refused`, nothing is looked for, and the page says that GitHub can't be reached.
- **A pull request that can't be read again isn't a failed write either.** But the page can't claim then that it shows what GitHub has.
- **Recognizing what was sent is a comparison**, of what is new there with what you wrote. The same review sent from two tabs can't be told apart. Both say the same, so nothing you wrote is lost.
- **Nothing is sent twice at the same time.** Until a write ends, in one of the three ways, gh-tracker refuses the same review, reply or general comment, whatever its text. Then you can send again.
- **gh-tracker's own pages follow the same rule.** They send a request again by themselves only when the token was refused, as nothing was done then.
- **An upload is the exception.** Nobody sees the file until its address is sent, so after a lost answer nothing is looked for, and adding it again does no harm.
