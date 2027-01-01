// Ticking issues under To triage, and giving those ticked one triage label. Only Issues and Needs you have them.
const ticking = (() => {
  const bar = document.getElementById("ticked");
  if (!bar) return { sync: () => {}, holds: () => false, setUp: () => {} };

  const AT_ONCE = 4; // Requests sent at the same time.
  const count = document.getElementById("ticked-count");
  const menu = document.getElementById("ticked-label");
  const note = document.getElementById("ticked-note");
  const untick = document.getElementById("untick");
  // Asked each time: a long section that starts folded gets its rows later (see app.js).
  const everyBox = () => [...document.querySelectorAll(".tick")];
  const everyGroup = () => [...document.querySelectorAll(".tick-group")];
  const boxesOf = (group) => [...group.closest("li").querySelectorAll(".tick")];
  const rowOf = (box) => box.closest("[data-ref]");
  const repoOf = (box) => rowOf(box).dataset.ref.split("#")[0];
  const ticked = () => everyBox().filter((box) => box.checked);
  const isShown = (box) => !box.closest("[hidden]"); // The filter hides a row, its group or its section.
  let sending = false;

  // Each repository's triage labels, asked for once: null until they are read, then { found } or { problem }.
  const labels = new Map();
  const readLabels = (repo) => {
    if (labels.has(repo)) return;
    labels.set(repo, null);
    server.read(`/triage-labels?repo=${encodeURIComponent(repo)}`).then(
      (answer) => labels.set(repo, { found: answer.labels }),
      (error) => labels.set(repo, { problem: error.message }),
    ).then(() => show());
  };

  const show = () => {
    for (const all of everyGroup()) {
      const shown = boxesOf(all).filter(isShown);
      const checked = shown.filter((box) => box.checked).length;
      all.checked = checked > 0 && checked === shown.length;
      all.indeterminate = checked > 0 && checked < shown.length;
    }
    const chosen = ticked();
    bar.hidden = chosen.length === 0;
    if (sending || !chosen.length) return; // While sending, the bar says how far it is.
    count.textContent = `${chosen.length} ticked`;
    const repos = [...new Set(chosen.map(repoOf))];
    repos.forEach(readLabels);
    const unread = repos.find((repo) => labels.get(repo)?.problem);
    let why = "", common = [];
    if (unread) why = `The labels of ${unread} couldn’t be read: ${labels.get(unread).problem}`;
    else if (repos.some((repo) => !labels.get(repo))) why = "Reading labels…";
    else {
      const [first, ...others] = repos.map((repo) => labels.get(repo).found);
      // Offered by meaning, which is what the label goes by when they don't all call it the same.
      common = first.filter(({ value }) => others.every((found) => found.some((label) => label.value === value))).map(({ value, name, title }) => {
        const isOne = others.every((found) => found.some((label) => label.value === value && label.name.toLowerCase() === name.toLowerCase()));
        return { value, name: isOne ? name : title };
      });
      if (!common.length) why = others.length ? "Their repositories have no triage label in common." : `${repos[0]} has no triage label you can set.`;
    }
    note.textContent = why;
    menu.hidden = !!why;
    const placeholder = new Option(`Label ${chosen.length} issue${chosen.length === 1 ? "" : "s"}…`, "");
    menu.replaceChildren(placeholder, ...common.map(({ value, name }) => new Option(name, value)));
  };

  document.addEventListener("change", ({ target }) => {
    if (target.matches(".tick-group")) for (const box of boxesOf(target).filter(isShown)) box.checked = target.checked;
    if (target.matches(".tick, .tick-group")) show();
  });
  const untickAll = () => {
    for (const box of everyBox()) box.checked = false;
    show();
  };
  untick.addEventListener("click", untickAll);

  // Those that couldn't be labelled, and why, until you dismiss them: also once the page is reloaded.
  const failed = document.getElementById("not-labelled");
  let failures = [];
  try { failures = JSON.parse(sessionStorage.getItem("ght-not-labelled")) || []; } catch {}
  const keep = (now) => {
    failures = now.sort((one, other) => one.ref.localeCompare(other.ref, undefined, { numeric: true })); // Answers come in any order.
    try { sessionStorage.setItem("ght-not-labelled", JSON.stringify(failures)); } catch {}
    failed.hidden = !failures.length;
    failed.querySelector("ul").replaceChildren(...failures.map(({ ref, address, why }) => {
      const item = document.createElement("li");
      item.append(Object.assign(document.createElement("a"), { className: "ref", href: address, textContent: ref }), ` ${why}`);
      return item;
    }));
  };
  keep(failures);
  failed.querySelector("button").addEventListener("click", () => keep([]));

  // Leaving would lose those not sent yet.
  addEventListener("beforeunload", (event) => {
    if (!sending) return;
    event.preventDefault();
    event.returnValue = "";
  });

  const setUp = ({ ask, reload }) => {
    const lock = (isLocked) => {
      sending = isLocked;
      for (const control of [...everyBox(), ...everyGroup(), menu, untick]) control.disabled = isLocked;
    };
    menu.addEventListener("change", async () => {
      const label = menu.value;
      const queue = ticked().map(rowOf);
      const total = queue.length;
      let done = 0, isGone = false;
      const progress = () => (count.textContent = `Labelling… ${done} of ${total} done`);
      // What failed before for one of these is about to be settled again.
      keep(failures.filter((failure) => !queue.some((row) => row.dataset.ref === failure.ref)));
      lock(true);
      progress();
      const work = async () => {
        for (let row; (row = queue.shift()); ) {
          const address = row.querySelector("a.title").getAttribute("href");
          try {
            await ask(`${address}/triage`, { label });
          } catch (error) {
            isGone ||= error instanceof server.NoAnswer;
            keep([...failures, { ref: row.dataset.ref, address, why: error.message }]);
          }
          done++;
          progress();
        }
      };
      await Promise.all(Array.from({ length: AT_ONCE }, work));
      lock(false);
      untickAll();
      if (!isGone) reload(); // Without gh-tracker there is no page to reload: a later check brings the list up to date.
    });
  };

  // `sync` is called when the filter has hidden or shown rows: only those shown stay ticked. `holds` says whether
  // reloading the page would lose your ticks.
  const sync = () => {
    if (sending) return;
    for (const box of everyBox()) if (!isShown(box)) box.checked = false;
    show();
  };
  return { sync, holds: () => ticked().length > 0, setUp };
})();
