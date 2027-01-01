// The form for a new issue. What you write there is saved as you type, until you create the issue or discard it.
(() => {
  const back = document.querySelector("#header .back");
  if (reading.listAddress) back.href = reading.listAddress;

  const form = document.getElementById("new-issue");
  const { repository, title, description } = form.elements;
  const create = form.querySelector(".create");
  const choose = form.querySelector(".labels-edit");
  const field = form.querySelector(".labels-field");
  const assign = form.querySelector(".people-edit");
  const assigneesField = form.querySelector(".assignees-field");
  const discard = form.querySelector(".discard");
  const refusal = form.querySelector(".refusal");
  const labelsStatus = form.querySelector(".labels-status");
  const saving = composing.knowingSaver((text, isLeaving) => server.post("/new-issue/text", text, isLeaving), form.querySelector(".saved"));

  // The labels you ticked, by name, or null until you tick one: then the one a new issue starts with in the repository
  // picked. Those it hasn't are kept, in case you go back to one that does.
  let wanted = JSON.parse(form.dataset.labels);
  let start; // That one, once the labels are read: none when no label there means needs triage.
  const chosen = () => wanted ?? (start ? [start] : []);
  let listed = []; // The labels of the repository picked, once read.
  let savedAt; // When they were read, when GitHub couldn't be reached since.
  let assignees = JSON.parse(form.dataset.assignees); // Their logins: they are of the repository picked.
  let isOffered = false; // Whether assignees are, which is once its labels are read, or can't be.
  const lower = (names) => new Set(names.map((name) => name.toLowerCase()));
  const picked = () => {
    const names = lower(chosen());
    return listed.filter(({ name }) => names.has(name.toLowerCase()));
  };
  // All you wrote, as it is saved; empty without a title and a description. `of` is `defaultValue` for what the page came
  // with.
  const written = (of = "value", repo = repository.value) => title[of].trim() || description[of].trim()
    ? JSON.stringify({ repository: repo, title: title[of], description: description[of], labels: wanted, assignees })
    : "";
  const pickedFirst = [...repository.options].find((option) => option.defaultSelected)?.value ?? "";
  const saved = written("defaultValue", pickedFirst);
  if (repository.value !== pickedFirst) assignees = []; // You picked another before the scripts ran, as below.
  saving.startFrom(saved, written());
  writing.dress(description, { repo: () => repository.value });

  const showStatus = (text) => {
    labelsStatus.textContent = text;
    labelsStatus.hidden = !text;
  };
  const controls = [create, discard, repository, title, description];
  // While something is asked of gh-tracker, nothing can be pressed or written. Labels are only chosen once they are read.
  let isLocked = false;
  const enable = () => {
    for (const control of controls) control.disabled = isLocked;
    choose.disabled = isLocked || !listed.length;
    assign.disabled = isLocked || !isOffered;
  };
  const lock = (locked) => {
    isLocked = locked;
    enable();
  };
  // Those ticked, beside the button.
  const showPicked = () => {
    for (const chip of choose.parentElement.querySelectorAll(".label")) chip.remove(); // The button stays, and keeps the focus.
    choose.after(...picked().map(({ name, color }) => {
      const chip = Object.assign(document.createElement("span"), { className: "label", textContent: name });
      chip.style.setProperty("--c", `#${color}`);
      return chip;
    }));
  };
  const offer = (labels, mayAssign = false, starting = undefined) => {
    listed = labels;
    start = starting;
    isOffered = mayAssign;
    enable();
    showPicked();
  };
  // Those ticked, beside theirs.
  const showAssignees = () => {
    for (const chip of assign.parentElement.querySelectorAll(".author")) chip.remove();
    assign.after(...assignees.map((login) => Object.assign(document.createElement("span"), { className: "author", textContent: `@${login}` })));
  };
  showAssignees();
  const askLabels = () => server.read(`/labels?${new URLSearchParams({ repo: repository.value })}`);
  const take = (answer) => {
    offer(answer.labels, answer.mayLabel, answer.start);
    savedAt = answer.savedAt;
    field.hidden = !answer.labels.length;
    assigneesField.hidden = !answer.mayLabel; // Where GitHub would drop them.
  };
  // Only the answer about the repository picked last counts.
  let asked = 0;
  let pending = null; // While they are read: resolves to false when they can't be.
  const readLabels = async () => {
    const asking = ++asked;
    field.hidden = assigneesField.hidden = false;
    offer([]);
    savedAt = undefined;
    if (!repository.value) return showStatus("");
    showStatus("Reading its labels…");
    try {
      const answer = await askLabels();
      if (asking !== asked) return;
      take(answer);
      showStatus("");
    } catch (error) {
      if (asking !== asked) return;
      offer([], true); // Whether you may assign isn't known: GitHub says who it didn't.
      showStatus(`The labels couldn’t be read. You can create the issue without any. ${error.message}`);
      return false;
    }
  };
  const startReading = () => {
    const started = readLabels().finally(() => { if (pending === started) pending = null; });
    pending = started;
  };
  startReading();

  const changed = () => saving.change(written());
  title.addEventListener("input", changed);
  description.addEventListener("input", changed);
  repository.addEventListener("change", () => {
    assignees = []; // People are of one repository.
    showAssignees();
    changed();
    startReading();
  });
  peoplePicker("assignee-menu", {
    repo: () => repository.value,
    ticked: () => assignees.map((login) => ({ login })),
    most: 10,
    change: (ticked) => {
      assignees = ticked;
      showAssignees();
      changed();
    },
  });
  labelPicker({
    labels: async () => {
      // Those that were saved are asked for again: GitHub may be reached by now.
      if (savedAt) {
        const asking = asked;
        const answer = await askLabels().catch(() => null);
        if (answer && asking === asked) take(answer);
      }
      return { labels: listed, savedAt };
    },
    ticked: chosen,
    change: (ticked) => {
      const here = lower(listed.map(({ name }) => name));
      wanted = [...chosen().filter((name) => !here.has(name.toLowerCase())), ...ticked];
      showPicked();
      changed();
    },
  });

  const act = async () => {
    if (create.disabled || attaching.holds(refusal, description)) return;
    lock(true);
    create.textContent = "Creating…";
    refusal.hidden = true;
    const stop = () => {
      lock(false);
      create.textContent = "Create issue";
    };
    if (await pending === false) return stop(); // The form says why, and that you can create it without any.
    changed(); // Also when nothing was typed since: what is created is what is saved.
    await saving.now();
    let answer = { error: saving.problem };
    if (!saving.problem) {
      answer = await server.post("/new-issue/create", { body: written(), was: saving.was(), labels: picked().map(({ name }) => name) }).catch(() => ({ error: server.SILENT }));
    }
    if (answer.ok) {
      saving.wasSent();
      // The issue's page says it.
      if (answer.problem) reading.remember(sessionStorage, "ght-unassigned", JSON.stringify({ address: answer.address, problem: answer.problem }));
      return location.replace(answer.address); // Back doesn't return to the form.
    }
    stop();
    refusal.textContent = answer.error;
    refusal.hidden = false;
  };
  create.addEventListener("click", act);
  discard.addEventListener("click", async () => {
    if (written() && !confirm("Discard this new issue?")) return;
    lock(true);
    if (await saving.drop()) {
      attaching.drop(description);
      return location.assign(back.href);
    }
    lock(false);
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
