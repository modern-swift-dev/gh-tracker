// The page of one issue, which comes whole. What you write there is saved as you type, and what you send or change there
// is read again from gh-tracker.
(() => {
  if (reading.listAddress) document.querySelector("#header .back").href = reading.listAddress;
  const decorate = () => {
    reading.updateTimes();
    for (const label of document.querySelectorAll(".label[data-color]")) label.style.setProperty("--c", `#${label.dataset.color}`);
  };
  decorate();

  if (!document.getElementById("run-menu")) return; // It couldn't be read.

  // Shows these parts of the page as they are now, around what you write. Agents still starting stay.
  const show = async (...parts) => {
    const response = await server.get(location.pathname).catch(() => null);
    if (!response?.ok) return;
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    page.getElementById("runs")?.append(...document.querySelectorAll("#runs .starting"));
    for (const part of parts) {
      const now = page.querySelector(part);
      if (now) document.querySelector(part)?.replaceWith(now);
    }
    decorate();
  };
  // Once it started, it shows running when the message is gone.
  runs.setUp({ buttons: document.querySelectorAll("#header .run"), ask: server.change, started: () => setTimeout(show, 6000, "#runs") });

  // All that changes the issue on GitHub. While one of them is sent, none can be used.
  const controls = () => [...document.querySelectorAll(".about .triage, .about .assign, #answer [type=submit]")];
  const showIssue = () => show("#header .heading", "#thread", ".about", "#answer .buttons");

  // The triage label and who is assigned. Their column is replaced once it changed, so it is listened to from above.
  const change = async (control, part, body) => {
    const locked = controls();
    if (locked.some((other) => other.disabled)) return;
    for (const other of locked) other.disabled = true;
    const label = control.matches(".assign") && control.textContent;
    if (label) control.textContent = body.assigned ? "Assigning…" : "Unassigning…";
    const { error } = await server.post(`${location.pathname}/${part}`, body).catch(() => ({ error: server.SILENT }));
    await showIssue(); // Something may have been done all the same.
    // What follows matters when the issue couldn't be read again: otherwise all of it was replaced.
    for (const other of locked) other.disabled = false;
    if (label) control.textContent = label;
    if (error) for (const option of control.options ?? []) option.selected = option.defaultSelected;
    const refusal = document.querySelector(`.about [data-of="${part}"]`);
    refusal.textContent = error ?? "";
    refusal.hidden = !error;
  };
  document.addEventListener("change", ({ target }) => target.matches(".about .triage") && change(target, "triage", { label: target.value }));
  document.addEventListener("click", ({ target }) => target.matches(".about .assign") && change(target, "assign", { assigned: target.dataset.assigned === "true" }));

  const form = document.getElementById("answer");
  if (!form) return; // Nothing can be written, closed or reopened.
  const { address, title } = form.dataset;
  const area = form.querySelector("textarea");
  const refusal = form.querySelector(".refusal");
  const saving = area && composing.knowingSaver((text, isLeaving) => server.post(`${address}/text`, { title, ...text }, isLeaving), form.querySelector(".saved"));
  if (area) {
    saving.startFrom(area.defaultValue);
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
    if (answer.ok) {
      button.textContent = PENDING[action];
      for (const other of buttons) other.disabled = true; // Until the page is reloaded.
      return location.reload();
    }
    button.textContent = label;
    await showIssue(); // Something may have been done all the same.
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
