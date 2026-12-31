// The form for a new issue. What you write there is saved as you type, until you create the issue or discard it.
(() => {
  const back = document.querySelector("#header .back");
  if (reading.listAddress) back.href = reading.listAddress;

  const form = document.getElementById("new-issue");
  const { repository, title, description, label } = form.elements;
  const create = form.querySelector(".create");
  const discard = form.querySelector(".discard");
  const refusal = form.querySelector(".refusal");
  const labelsStatus = form.querySelector(".labels-status");
  const saving = composing.knowingSaver((text, isLeaving) => server.post("/new-issue/text", text, isLeaving), form.querySelector(".saved"));

  // The label to pick among those the repository has: the one you chose, or else the one a new issue starts with.
  let wanted = form.dataset.label;
  // All you wrote, as it is saved; empty without a title and a description.
  const written = () => title.value.trim() || description.value.trim()
    ? JSON.stringify({ repository: repository.value, title: title.value, description: description.value, label: wanted || null })
    : "";
  saving.startFrom(written());

  const showStatus = (text) => {
    labelsStatus.textContent = text;
    labelsStatus.hidden = !text;
  };
  const offer = (labels) => {
    label.replaceChildren(label.options[0], ...labels.map(({ value, name }) => new Option(name, value)));
    label.value = labels.some(({ value }) => value === wanted) ? wanted : "";
    label.disabled = !labels.length;
  };
  // Only the answer about the repository picked last counts.
  let asked = 0;
  const readLabels = async () => {
    const reading = ++asked;
    offer([]);
    if (!repository.value) return showStatus("");
    showStatus("Reading its labels…");
    try {
      const { labels } = await server.read(`/triage-labels?${new URLSearchParams({ repo: repository.value })}`);
      if (reading !== asked) return;
      offer(labels);
      showStatus("");
    } catch (error) {
      if (reading === asked) showStatus(`The labels couldn’t be read. You can create the issue without one. ${error.message}`);
    }
  };
  readLabels();

  const changed = () => saving.change(written());
  title.addEventListener("input", changed);
  description.addEventListener("input", changed);
  repository.addEventListener("change", () => { changed(); readLabels(); });
  label.addEventListener("change", () => { wanted = label.value; changed(); });

  const controls = [create, discard, repository, title, description, label];
  // While something is asked of gh-tracker, nothing can be pressed or written.
  const lock = () => {
    const were = controls.map((control) => control.disabled);
    for (const control of controls) control.disabled = true;
    return () => controls.forEach((control, i) => (control.disabled = were[i]));
  };
  const act = async () => {
    if (create.disabled) return;
    const unlock = lock();
    create.textContent = "Creating…";
    refusal.hidden = true;
    changed(); // Also when nothing was typed since: what is created is what is saved.
    await saving.now();
    let answer = { error: saving.problem };
    if (!saving.problem) {
      answer = await server.post("/new-issue/create", { body: written(), was: saving.was(), label: label.value || null }).catch(() => ({ error: server.SILENT }));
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
    if (await saving.drop()) return location.assign(back.href);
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
