// The page of one issue, which comes whole. What you write there is saved as you type, and what you send or change there
// is read again from gh-tracker.
(() => {
  if (reading.listAddress) {
    const back = document.querySelector("#header .back");
    back.href = reading.listAddress;
    if (new URL(back.href).searchParams.get("view") !== "issues") back.textContent = "← List"; // You came from another view.
  }
  const decorate = () => {
    reading.updateTimes();
    for (const label of document.querySelectorAll(".label[data-color]")) label.style.setProperty("--c", `#${label.dataset.color}`);
  };
  decorate();

  if (!document.getElementById("run-menu")) return; // It couldn't be read.

  const heading = () => document.querySelector("#header h1").textContent;
  const repo = location.pathname.split("/").slice(2, 4).join("/");
  const number = Number(location.pathname.split("/")[4]);
  const dress = (area) => writing.dress(area, { repo: () => repo, number });
  // What an edit can change. The rest stays, as buttons there may be waiting for what was asked of them.
  const showText = () => show("#header .heading", "#saved-copy", "#thread");
  let answering = null; // What saves the comment under the conversation.
  const edits = new WeakMap(); // Of each edit's form: what saves it, and what keeps it up with GitHub.
  // All that is written is saved before the page is read again.
  const flush = () => Promise.all([answering, ...[...document.querySelectorAll(".edit-form")].map((form) => edits.get(form)?.saving)].map((saving) => saving?.now()));

  // An edit of the title and description, or of a comment of yours: see render_issue.py. What you write there is saved as
  // you type, until you save it on GitHub or cancel.
  const setUpEdit = (form) => {
    const comment = form.dataset.of === "issue" ? null : Number(form.dataset.of);
    const fields = [...form.querySelectorAll("input, textarea")]; // Their names are those of GitHub's texts.
    const [cancel, submit] = form.querySelectorAll(".buttons button");
    const refusal = form.querySelector(".refusal");
    const theirs = form.querySelector(".now");
    let since = JSON.parse(form.dataset.since); // What GitHub had when you started.
    dress(form.querySelector("textarea"));
    let replaced = null; // What it has now, once it said that this isn't that anymore.
    let isSending = false;
    // As gh-tracker compares them: but for line ends and what is blank at the end, and around a title.
    const same = (name, one, other) => {
      const [first, second] = [one, other].map((text) => text.replace(/\r\n?/g, "\n")[name === "title" ? "trim" : "trimEnd"]());
      return first === second;
    };
    // `of` is `defaultValue` for what the page came with.
    const isChanged = (of = "value") => fields.some((field) => !same(field.name, field[of], since[field.name]));
    // As it is saved: empty when it says what it said.
    const written = (of = "value") => isChanged(of) ? JSON.stringify({ title: null, ...Object.fromEntries(fields.map((field) => [field.name, field[of]])), since }) : "";
    const saving = composing.knowingSaver((text, isLeaving) => server.post(`${location.pathname}/edit`, { title: heading(), comment, ...text }, isLeaving), form.querySelector(".saved"));
    const saved = written("defaultValue");
    const isTyped = written() !== saved;

    // The texts you left alone say what GitHub has now.
    const follow = (now) => {
      for (const field of fields) {
        if (!same(field.name, since[field.name], now[field.name]) && same(field.name, field.value, since[field.name])) field.value = since[field.name] = now[field.name];
      }
    };
    follow(JSON.parse(form.dataset.now));
    saving.startFrom(saved, isTyped ? written() : saved);
    // Shows what GitHub has in the texts you changed, when you can replace that. Null when there is nothing to show.
    const showReplaced = (now) => {
      replaced = now;
      submit.textContent = now ? "Replace it" : "Save";
      theirs.hidden = !now;
      if (!now) return;
      follow(now);
      const others = fields.filter((field) => !same(field.name, since[field.name], now[field.name]));
      theirs.replaceChildren(
        Object.assign(document.createElement("p"), { textContent: "On GitHub now:" }),
        ...others.map((field) => Object.assign(document.createElement("pre"), { textContent: now[field.name] || "(empty)" })),
      );
    };

    const lock = (locked) => {
      isSending = cancel.disabled = submit.disabled = locked;
      for (const field of fields) field.readOnly = locked;
    };
    const drop = async () => {
      if (isSending) return;
      const isDropping = isChanged();
      if (isDropping && !confirm("Drop your changes?")) return;
      lock(true);
      const isDropped = await saving.drop();
      lock(false);
      if (!isDropped) return;
      attaching.drop(form.querySelector("textarea"));
      const isStale = isDropping || replaced;
      if (replaced) since = replaced;
      for (const field of fields) field.value = since[field.name];
      form.hidden = true;
      refusal.hidden = true;
      showReplaced(null);
      if (isStale) await showText(); // As GitHub has it now.
    };
    const save = async () => {
      if (isSending || attaching.holds(refusal, form.querySelector("textarea"))) return;
      if (replaced) since = replaced; // It's what you now replace.
      if (!isChanged()) return drop();
      lock(true);
      submit.textContent = "Saving…";
      refusal.hidden = theirs.hidden = true;
      saving.change(written());
      await saving.now();
      let answer = { error: saving.problem };
      if (!saving.problem) {
        answer = await server.post(`${location.pathname}/save`, { title: heading(), comment, body: written(), was: saving.was() }).catch(() => ({ error: server.SILENT }));
      }
      if (answer.ok) {
        saving.wasSent();
        await attaching.settled(); // Of the other boxes.
        await flush();
        return location.reload(); // Locked until then.
      }
      lock(false);
      refusal.textContent = answer.error;
      refusal.hidden = false;
      showReplaced(answer.now ?? null);
      if (answer.now) saving.change(written());
      await showText(); // Something may have been done all the same.
    };

    form.addEventListener("input", () => saving.change(written()));
    cancel.addEventListener("click", drop);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      save();
    });
    form.addEventListener("keydown", (event) => {
      if (composing.sendingKey(event)) {
        event.preventDefault();
        save();
      } else if (event.key === "Enter" && event.target.matches("input")) {
        event.preventDefault(); // Enter alone saves nothing.
      }
    });
    edits.set(form, { saving, follow });
  };

  // The forms that are open move into the new thread, with all they have, also what you typed while GitHub was read.
  const replaceThread = (shown, now) => {
    const focused = document.activeElement;
    const { selectionStart, selectionEnd, selectionDirection, scrollTop } = focused;
    const thread = document.adoptNode(now);
    for (const open of shown.querySelectorAll(".edit-form:not([hidden])")) {
      const fresh = thread.querySelector(`.edit-form[data-of="${open.dataset.of}"]`);
      if (!fresh) { // It can't be saved anymore: the new thread shows what is saved of it.
        attaching.drop(open.querySelector("textarea"));
        continue;
      }
      edits.get(open).follow(JSON.parse(fresh.dataset.now));
      fresh.replaceWith(open);
    }
    shown.replaceWith(thread);
    for (const form of thread.querySelectorAll(".edit-form")) if (!edits.has(form)) setUpEdit(form);
    if (focused === document.activeElement || !thread.contains(focused)) return;
    focused.focus({ preventScroll: true });
    if (selectionStart != null) focused.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
    focused.scrollTop = scrollTop;
  };

  // Shows these parts of the page as they are now, around what you write. Agents still starting stay.
  const show = async (...parts) => {
    await flush();
    const response = await server.get(location.pathname).catch(() => null);
    if (!response?.ok) return;
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    page.getElementById("runs")?.append(...document.querySelectorAll("#runs .starting"));
    for (const part of parts) {
      const now = page.querySelector(part);
      const shown = document.querySelector(part);
      if (now && shown) part === "#thread" ? replaceThread(shown, now) : shown.replaceWith(now);
    }
    decorate();
  };
  // Once it started, it shows running when the message is gone.
  runs.setUp({ buttons: document.querySelectorAll("#header .run"), ask: server.change, started: () => setTimeout(show, 6000, "#runs") });

  // All that changes the issue on GitHub. While one of them is sent, none can be used.
  const controls = () => [...document.querySelectorAll("#header .status-button, .about .labels-edit, .about .assign, .about .people-edit, #answer [type=submit]")];
  const showIssue = () => show("#header .heading", "#saved-copy", "#thread", ".about", "#answer .buttons");

  // Its status, labels and who is assigned. What holds them is replaced once they changed, so they are listened to from
  // above. `shown` is what says that it is being sent.
  const change = async (control, part, body, pending, shown = control) => {
    const locked = controls();
    if (locked.some((other) => other.disabled)) return;
    for (const other of locked) other.disabled = true;
    const label = shown.textContent;
    shown.textContent = pending;
    const { error } = await server.post(`${location.pathname}/${part}`, body).catch(() => ({ error: server.SILENT }));
    await showIssue(); // Something may have been done all the same.
    // What follows matters when the issue couldn't be read again: otherwise all of it was replaced.
    for (const other of locked) other.disabled = false;
    shown.textContent = label;
    const refusal = document.querySelector(`.refusal[data-of="${part}"]`);
    refusal.textContent = error ?? "";
    refusal.hidden = !error;
  };
  document.addEventListener("click", ({ target }) => {
    if (!target.matches(".about .assign")) return;
    const assigned = target.dataset.assigned === "true";
    change(target, "assign", { assigned }, assigned ? "Assigning…" : "Unassigning…");
  });

  // The menu of statuses, which opens under the badge by the title: see render_issue.py.
  const statusMenu = () => document.getElementById("status-menu");
  const statusButton = () => document.querySelector("#header .status-button");
  const placeStatusMenu = () => {
    const menu = statusMenu();
    if (!menu?.matches(":popover-open")) return;
    const rect = statusButton().getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = menu;
    const below = rect.bottom + 6;
    menu.style.top = `${Math.max(8, below + height > innerHeight ? rect.top - 6 - height : below)}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - width - 8))}px`;
  };
  addEventListener("resize", placeStatusMenu);
  addEventListener("scroll", placeStatusMenu, { passive: true });
  // It doesn't bubble.
  document.addEventListener("toggle", ({ target, newState }) => {
    if (target.id !== "status-menu" || newState !== "open") return;
    for (const form of target.querySelectorAll(".duplicate-form")) {
      form.hidden = true;
      form.reset();
      form.previousElementSibling.setAttribute("aria-expanded", "false");
    }
    placeStatusMenu();
    (target.querySelector("[aria-current]") ?? target.querySelector(".status-option")).focus();
  }, true);
  const setStatus = async (status, duplicate) => {
    statusMenu().hidePopover();
    const button = statusButton();
    await change(button, "status", { status, duplicate }, "Changing…", button.querySelector("span"));
    if (document.activeElement === document.body) statusButton()?.focus();
  };
  document.addEventListener("click", ({ target }) => {
    const option = target.closest(".status-option");
    if (!option) return;
    if (option.hasAttribute("aria-current")) return statusMenu().hidePopover();
    if (!option.hasAttribute("aria-expanded")) return setStatus(option.dataset.status, "");
    const form = option.nextElementSibling; // The duplicate one asks for the other issue first.
    form.hidden = false;
    option.setAttribute("aria-expanded", "true");
    placeStatusMenu();
    form.elements.duplicate.focus();
  });
  document.addEventListener("submit", (event) => {
    if (!event.target.matches(".duplicate-form")) return;
    event.preventDefault();
    setStatus(event.target.dataset.status, event.target.elements.duplicate.value);
  });
  // The arrows go up and down the menu.
  document.addEventListener("keydown", (event) => {
    if ((event.key !== "ArrowDown" && event.key !== "ArrowUp") || !event.target.closest("#status-menu")) return;
    const stops = [...statusMenu().querySelectorAll("button, input")].filter((stop) => stop.checkVisibility());
    const at = stops.indexOf(event.target) + (event.key === "ArrowDown" ? 1 : -1);
    event.preventDefault();
    stops[Math.max(0, Math.min(stops.length - 1, at))].focus();
  });

  // The repository's labels are read when the picker is first opened, and again after what you applied, or when GitHub
  // couldn't be reached.
  let listed = null;
  labelPicker({
    labels: () => (listed ??= server.read(`/labels?${new URLSearchParams({ repo })}`).then(
      (answer) => {
        if (answer.savedAt) listed = null;
        return answer;
      },
      (error) => { listed = null; throw error; },
    )),
    ticked: () => [...document.querySelectorAll(".about .tags .label")].map((label) => label.textContent),
    apply: async (changes) => {
      listed = null;
      await change(document.querySelector(".about .labels-edit"), "labels", changes, "Applying…");
      if (document.activeElement === document.body) document.querySelector(".about .labels-edit")?.focus();
    },
  });

  peoplePicker("assignee-menu", {
    repo: () => repo,
    ticked: () => [...document.querySelectorAll(".about .assignees [data-login]")].map(({ dataset }) => ({ ...dataset })),
    most: 10,
    apply: async (changes) => {
      await change(document.querySelector(".about .people-edit"), "assignees", changes, "Applying…");
      if (document.activeElement === document.body) document.querySelector(".about .people-edit")?.focus();
    },
  });
  // Who the form for a new issue asked to assign, and GitHub didn't.
  const unassigned = JSON.parse(reading.recall(sessionStorage, "ght-unassigned"));
  if (unassigned?.address === location.pathname) {
    reading.remember(sessionStorage, "ght-unassigned", null);
    const refusal = document.querySelector('.refusal[data-of="assignees"]');
    refusal.textContent = unassigned.problem;
    refusal.hidden = false;
  }

  for (const form of document.querySelectorAll(".edit-form")) setUpEdit(form);
  document.addEventListener("click", ({ target }) => {
    const opener = target.closest(".edit-button");
    if (!opener) return;
    const form = opener.closest("section, li").querySelector(":scope > .edit-form");
    form.hidden = false;
    const first = form.querySelector("input, textarea");
    first.focus();
    first.setSelectionRange(first.value.length, first.value.length);
  });
  // An edit that can't be saved anymore can only be deleted.
  document.addEventListener("click", async ({ target }) => {
    const button = target.closest(".lost-edit .delete");
    if (!button || !confirm("Delete this unsent edit?")) return;
    const lost = button.closest(".lost-edit");
    const comment = lost.dataset.of === "issue" ? null : Number(lost.dataset.of);
    button.disabled = true;
    const { error } = await server.post(`${location.pathname}/edit`, { title: heading(), comment, body: "", was: [lost.dataset.saved] }).catch(() => ({ error: server.SILENT }));
    if (!error) {
      lost.remove();
      return showText();
    }
    button.disabled = false;
    lost.querySelector(".refusal").textContent = error;
    lost.querySelector(".refusal").hidden = false;
  });

  const form = document.getElementById("answer");
  if (!form) return; // Nothing can be written, closed or reopened.
  const { address, title } = form.dataset;
  const area = form.querySelector("textarea");
  const refusal = form.querySelector(".refusal");
  const saving = area && composing.knowingSaver((text, isLeaving) => server.post(`${address}/text`, { title, ...text }, isLeaving), form.querySelector(".saved"));
  answering = saving;
  if (area) {
    dress(area);
    saving.startFrom(area.defaultValue, area.value);
    area.addEventListener("input", () => saving.change(area.value));
  }

  // Each button's value is what it asks for.
  const PENDING = { comment: "Commenting…", completed: "Closing…", not_planned: "Closing…", reopen: "Reopening…" };
  const act = async (button) => {
    const buttons = controls();
    if (!button || buttons.some((other) => other.disabled)) return;
    const action = button.value;
    const label = button.textContent;
    button.textContent = PENDING[action];
    // Reopening sends no text, and neither does closing when you can't comment.
    const sends = action !== "reopen" && "commentable" in form.dataset ? { area, saving } : {};
    const [part, more] = action === "comment" || action === "reopen" ? [action, {}] : ["close", { reason: action }];
    const answer = await composing.send({ ...sends, buttons, refusal }, async (written) => {
      await saving?.now(); // Also when its text stays: the page is reloaded with what is saved.
      return server.post(`${address}/${part}`, { title, ...more, ...written });
    });
    if (answer?.ok) {
      button.textContent = PENDING[action];
      for (const other of buttons) other.disabled = true; // Until the page is reloaded.
      await attaching.settled(); // Of the other boxes.
      await flush();
      return location.reload();
    }
    button.textContent = label;
    if (answer) await showIssue(); // Something may have been done all the same.
  };
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    act(event.submitter);
  });
  form.addEventListener("keydown", (event) => {
    if (!composing.sendingKey(event)) return;
    event.preventDefault();
    act(form.querySelector('[value="comment"]'));
  });
})();
