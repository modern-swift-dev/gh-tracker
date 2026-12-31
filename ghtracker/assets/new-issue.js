// The form for a new issue. What you write there is saved as you type, until you create the issue or discard it.
(() => {
  const back = document.querySelector("#header .back");
  if (reading.listAddress) back.href = reading.listAddress;

  const form = document.getElementById("new-issue");
  const { repository, title, description } = form.elements;
  const create = form.querySelector(".create");
  const choose = form.querySelector(".labels-edit");
  const field = form.querySelector(".labels-field");
  const discard = form.querySelector(".discard");
  const refusal = form.querySelector(".refusal");
  const labelsStatus = form.querySelector(".labels-status");
  const saving = composing.knowingSaver((text, isLeaving) => server.post("/new-issue/text", text, isLeaving), form.querySelector(".saved"));

  // The labels you want, by name: those you ticked, or else the one a new issue starts with. Those the repository
  // picked hasn't are kept, in case you go back to one that does.
  let wanted = JSON.parse(form.dataset.labels);
  let listed = []; // The labels of the repository picked, once read.
  const lower = (names) => new Set(names.map((name) => name.toLowerCase()));
  const picked = () => {
    const names = lower(wanted);
    return listed.filter(({ name }) => names.has(name.toLowerCase()));
  };
  // All you wrote, as it is saved; empty without a title and a description.
  const written = () => title.value.trim() || description.value.trim()
    ? JSON.stringify({ repository: repository.value, title: title.value, description: description.value, labels: wanted })
    : "";
  saving.startFrom(written());
  writing.dress(description, { repo: () => repository.value });

  const showStatus = (text) => {
    labelsStatus.textContent = text;
    labelsStatus.hidden = !text;
  };
  // Those ticked, beside the button.
  const showPicked = () => {
    for (const chip of choose.parentElement.querySelectorAll(".label")) chip.remove(); // The button stays, and keeps the focus.
    choose.after(...picked().map(({ name, color }) => {
      const chip = Object.assign(document.createElement("span"), { className: "label", textContent: name });
      chip.dataset.color = color;
      chip.style.setProperty("--c", `#${color}`);
      return chip;
    }));
  };
  const offer = (labels) => {
    listed = labels;
    choose.disabled = !labels.length;
    showPicked();
  };
  // Only the answer about the repository picked last counts.
  let asked = 0;
  const readLabels = async () => {
    const reading = ++asked;
    field.hidden = false;
    offer([]);
    if (!repository.value) return showStatus("");
    showStatus("Reading its labels…");
    try {
      const { labels } = await server.read(`/labels?${new URLSearchParams({ repo: repository.value })}`);
      if (reading !== asked) return;
      offer(labels);
      field.hidden = !labels.length; // None either where you may not label issues.
      showStatus("");
    } catch (error) {
      if (reading === asked) showStatus(`The labels couldn’t be read. You can create the issue without any. ${error.message}`);
    }
  };
  readLabels();

  const changed = () => saving.change(written());
  title.addEventListener("input", changed);
  description.addEventListener("input", changed);
  repository.addEventListener("change", () => { changed(); readLabels(); });
  labelPicker({
    labels: async () => listed,
    ticked: () => wanted,
    change: (ticked) => {
      const here = lower(listed.map(({ name }) => name));
      wanted = [...wanted.filter((name) => !here.has(name.toLowerCase())), ...ticked];
      showPicked();
      changed();
    },
  });

  const controls = [create, discard, repository, title, description, choose];
  // While something is asked of gh-tracker, nothing can be pressed or written.
  const lock = () => {
    const were = controls.map((control) => control.disabled);
    for (const control of controls) control.disabled = true;
    return () => controls.forEach((control, i) => (control.disabled = were[i]));
  };
  const act = async () => {
    if (create.disabled || attaching.holds(refusal, description)) return;
    const unlock = lock();
    create.textContent = "Creating…";
    refusal.hidden = true;
    changed(); // Also when nothing was typed since: what is created is what is saved.
    await saving.now();
    let answer = { error: saving.problem };
    if (!saving.problem) {
      answer = await server.post("/new-issue/create", { body: written(), was: saving.was(), labels: picked().map(({ name }) => name) }).catch(() => ({ error: server.SILENT }));
    }
    if (answer.ok) {
      saving.wasSent();
      return location.replace(answer.address); // Back doesn't return to the form.
    }
    unlock();
    create.textContent = "Create issue";
    refusal.textContent = answer.error;
    refusal.hidden = false;
  };
  create.addEventListener("click", act);
  discard.addEventListener("click", async () => {
    if (written() && !confirm("Discard this new issue?")) return;
    const unlock = lock();
    if (await saving.drop()) {
      attaching.drop(description);
      return location.assign(back.href);
    }
    unlock();
  });
  form.addEventListener("submit", (event) => event.preventDefault());
  form.addEventListener("keydown", (event) => {
    if (composing.sendingKey(event)) {
      event.preventDefault();
      act();
    } else if (event.key === "Enter" && event.target === title) {
      event.preventDefault(); // Enter alone creates nothing.
    }
  });
})();
