// Reply, under a comment that waits for you on the list: the box of a review's page or of an issue's, with the same draft,
// sent by the same requests. app.js loads this, and what it needs, the first time you reply.
const replying = (() => {
  const boxes = new Map(); // By what the draft is for. All the comments of a conversation have the same one.
  // Of a comment's button: its thread, if it has one, and the address of the page where it is.
  const placeOf = (button) => ({ thread: button.dataset.thread ?? null, address: button.closest("li").querySelector(".comment").pathname });
  const keyOf = (button) => {
    const { thread, address } = placeOf(button);
    return `${address} ${thread ?? ""}`;
  };

  const makeBox = (button, sent) => {
    const { thread, address } = placeOf(button);
    const row = button.closest("[data-ref]");
    const [repo, number] = row.dataset.ref.split("#");
    const title = row.querySelector(".line1 > .title").textContent.trim();
    const isIssue = address.startsWith("/issue/");
    const form = Object.assign(document.createElement("form"), { className: "replying", hidden: true });
    form.innerHTML = `<textarea rows="3"></textarea><p class="saved" role="status"></p><div class="refusal" role="alert" hidden></div>
      <p class="buttons"><button type="button" class="button cancel">Close</button><button type="submit" class="button primary"></button></p>`;
    const [area, refusal, cancel, submit] = ["textarea", ".refusal", ".cancel", "[type=submit]"].map((selector) => form.querySelector(selector));
    area.placeholder = thread ? "Reply in the thread, in Markdown" : `Comment on the ${isIssue ? "issue" : "pull request"}, in Markdown`;
    area.ariaLabel = thread ? "Reply in the thread" : `Comment on ${row.dataset.ref}`;
    const label = (submit.textContent = thread ? "Reply on GitHub" : "Comment on GitHub");
    const saving = composing.knowingSaver((text, isLeaving) => server.post(`${address}/text`, { about: thread ?? "comment", title, ...text }, isLeaving), form.querySelector(".saved"));
    area.addEventListener("input", () => saving.change(area.value));

    const isSending = () => submit.disabled;
    const holds = () => isSending() || composing.unsaved.has(saving) || attaching.isUploading(area) || (!form.hidden && !form.closest("[hidden], details:not([open])"));
    const hasFocus = () => form.contains(document.activeElement) || document.activeElement === document.body;
    const answered = () => form.parentElement; // The comment it is under.

    // Puts what gh-tracker has in the box, unless what is there is newer: a file can still be on its way to a closed one.
    const read = async () => {
      let before, texts;
      do {
        before = composing.edits();
        ({ texts } = await server.read(`${address}/drafts`));
      } while (composing.edits() !== before);
      if (!form.hidden || holds()) return;
      area.value = texts[thread ?? "comment"] ?? "";
      saving.startFrom(area.value);
    };
    const open = async (from) => {
      if (isSending()) return;
      if (form.hidden) await read();
      if (from.closest("li") !== answered()) from.after(form);
      if (form.hidden) refusal.hidden = true;
      form.hidden = false;
      writing.dress(area, { repo: () => repo, number: Number(number), compact: true });
      area.focus();
    };
    // Your text stays saved. When it can't be, so does the box, which says why.
    const close = async () => {
      if (isSending()) return;
      await saving.now();
      if (composing.unsaved.has(saving) || isSending()) return;
      const hadFocus = hasFocus();
      form.hidden = true;
      if (hadFocus) answered().querySelector(".reply").focus();
    };
    const send = async () => {
      const where = thread ? ["reply", { thread, comment: Number(answered().querySelector(".reply").dataset.first) }] : ["comment", {}];
      const sending = composing.send({ area, saving, buttons: [submit, cancel], refusal }, (written) => server.post(`${address}/${where[0]}`, { title, ...where[1], ...written }));
      if (isSending()) submit.textContent = "Sending…";
      const answer = await sending;
      if (!answer) return;
      submit.textContent = label;
      const isStillThere = hasFocus();
      if (answer.ok) {
        form.hidden = true;
        const comments = [...answered().parentElement.children];
        const at = comments.indexOf(answered());
        for (const comment of comments) {
          const button = comment.querySelector(".reply");
          if (button && boxes.get(keyOf(button)) === box) button.replaceWith(Object.assign(document.createElement("p"), { className: "replied", textContent: "Sent" }));
        }
        const next = [...comments.slice(at + 1), ...comments.slice(0, at).reverse()].find((comment) => !comment.querySelector(".replied"));
        sent(row, next ?? null, isStillThere);
      } else {
        if (answer.error !== server.SILENT) refusal.append(" ", Object.assign(document.createElement("a"), { href: answered().querySelector(".comment").href, textContent: isIssue ? "Open the issue" : "Open the review" }));
        if (isStillThere) area.focus();
      }
    };

    cancel.addEventListener("click", close);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      send();
    });
    form.addEventListener("keydown", (event) => {
      if (!composing.sendingKey(event)) return;
      event.preventDefault();
      send();
    });
    // Before the toolbar and the preview, which keep it to themselves. While suggestions are open, it closes those.
    form.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || form.querySelector(".completions:popover-open")) return;
      event.stopPropagation(); // On the list, it would clear the filter.
      if (!event.isComposing) close();
    }, true);
    const box = { open, holds };
    return box;
  };

  return {
    // Opens the box under the comment of that button, with what you wrote there and haven't sent. `sent` is told once you
    // send it: the row, another comment of it that still waits, and whether the focus didn't go elsewhere meanwhile.
    open: async (button, sent) => {
      const key = keyOf(button);
      if (!boxes.has(key)) boxes.set(key, makeBox(button, sent));
      await boxes.get(key).open(button);
    },
    // Whether the page must stay as it is: a box is open, being sent, or has something that isn't saved yet.
    holds: () => [...boxes.values()].some((box) => box.holds()),
  };
})();
