// The pickers of many at once: a repository's labels, on an issue's page and in the form for a new one, and the people to
// assign or to ask for a review, there and on a review's page. Each is a popover, opened by the buttons that name it.
//
// `ticked` gives what is ticked as it opens. With its Apply button, `apply` is given what you ticked and unticked, and
// closing it otherwise drops that. Without, `change` is given all that is ticked, at each tick.
const { labelPicker, peoplePicker } = (() => {
  const PAUSE_MS = 200; // In your typing, before GitHub is asked about what you typed.

  const element = (tag, properties) => Object.assign(document.createElement(tag), properties);
  const lower = (text) => text.toLowerCase();

  // `kind` says what is picked, and `read` resolves to all there is to pick from, as `items`, and to what is to be said
  // of them all, as `about`, if anything. With `search`, which resolves to those that a text finds among the rest, it is
  // asked when none of them match. At most `most` can be ticked.
  const picker = (id, kind, { read, search, ticked, apply, change, most }) => {
    const menu = document.getElementById(id);
    const filter = menu.querySelector("input");
    const note = menu.querySelector(":scope > p");
    const list = menu.querySelector(".pick-list");
    const applying = menu.querySelector(".pick-apply");

    const typed = () => filter.value.trim().replace(kind.sign, "");
    const boxes = () => [...list.querySelectorAll("input")];
    const values = (some) => some.map((box) => box.value);
    // `defaultChecked` is whether it was ticked as the picker opened.
    const changes = () => ({
      add: values(boxes().filter((box) => box.checked && !box.defaultChecked)),
      remove: values(boxes().filter((box) => !box.checked && box.defaultChecked)),
    });

    // Of the last opening.
    let rows = new Map(); // By key: each keeps its tick.
    let first = []; // Those ticked as it opened.
    let offered = null; // Those read, once they are.
    let answers = new Map(); // What `search` found, by text.
    let found = new Set(); // Those it found for the text in the filter.
    let problem = ""; // Why they couldn't be read.
    let about = ""; // What the note always says of those read.
    let state = ""; // What the note says in the place of what the list shows.

    const rowOf = (item, isTicked = false) => {
      const key = kind.key(item);
      if (rows.has(key)) return rows.get(key);
      const box = element("input", { type: "checkbox", value: kind.value(item), defaultChecked: isTicked });
      const row = element("label", { className: `pick-option ${kind.className}` });
      row.append(box, ...kind.parts(item));
      row.item = item;
      rows.set(key, row);
      return row;
    };
    const tell = () => {
      const all = [...list.children];
      const isFull = boxes().filter((box) => box.checked).length >= (most ?? Infinity);
      for (const box of boxes()) box.disabled = isFull && !box.checked;
      const isFiltered = search && typed();
      const said = state || (!all.length && !isFiltered ? kind.none : all.every((row) => row.hidden) ? kind.noMatch : isFull ? kind.full : "");
      note.textContent = [about, said].filter(Boolean).join(" ");
    };
    const narrow = () => {
      const text = lower(typed());
      for (const row of list.children) row.hidden = !(found.has(row) || kind.matches(row.item, text));
      tell();
    };

    // Only what answers the last opening and the last text counts.
    let openings = 0;
    let asked = 0;
    // Shows what matches the filter, then adds what only `search` finds.
    const look = async () => {
      if (!offered) return; // They are still being read.
      const asking = ++asked;
      const text = typed();
      // Those ticked stay listed, also when only a search found them.
      const kept = [...rows.values()].filter((row) => row.firstChild.checked && !offered.includes(row));
      list.replaceChildren(...new Set([...first, ...kept, ...offered]));
      found = new Set();
      state = text ? "" : problem;
      if (!search || !text || offered.some((row) => kind.matches(row.item, lower(text)))) return narrow();
      let items = answers.get(text);
      if (!items) {
        state = "Looking…";
        narrow();
        await new Promise((later) => setTimeout(later, PAUSE_MS));
        if (asking !== asked) return;
        try {
          items = await search(text);
        } catch (error) {
          if (asking !== asked) return;
          state = `GitHub couldn’t be asked. ${error.message}`;
          return narrow();
        }
        if (asking !== asked) return;
        answers.set(text, items);
        state = "";
      }
      found = new Set(items.map((item) => rowOf(item)));
      list.append(...[...found].filter((row) => !row.isConnected)); // Nothing else moves: your cursor may be on it.
      narrow();
    };

    // Under the button that opened it, or over it where there is more room.
    const place = () => {
      const rect = document.querySelector(`[popovertarget="${id}"]`)?.getBoundingClientRect();
      if (!rect) return;
      const below = innerHeight - rect.bottom - 14;
      const above = rect.top - 14;
      const isBelow = below >= Math.min(440, above);
      menu.style.top = isBelow ? `${rect.bottom + 6}px` : "auto";
      menu.style.bottom = isBelow ? "auto" : `${innerHeight - rect.top + 6}px`;
      menu.style.maxHeight = `${Math.max(180, Math.min(440, isBelow ? below : above))}px`;
      menu.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8))}px`;
    };

    const open = async () => {
      const opening = ++openings;
      filter.value = "";
      list.replaceChildren();
      rows = new Map();
      answers = new Map();
      offered = null;
      if (applying) applying.disabled = true;
      note.textContent = kind.reading;
      place();
      let answer = { items: [], about: "" };
      problem = "";
      try {
        answer = await read();
      } catch (error) {
        problem = `${kind.unreadable} ${error.message}`;
      }
      if (opening !== openings) return;
      const { items } = answer;
      about = answer.about;
      if (problem && !kind.keepsTicked) {
        note.textContent = problem;
        return;
      }
      // Those ticked come first, and stay there while you tick.
      first = kind.first(items, ticked()).map((item) => rowOf(item, true));
      offered = items.map((item) => rowOf(item));
      look();
      place();
    };

    menu.addEventListener("toggle", (event) => {
      if (event.newState === "open") return open();
      openings++;
      asked++;
    });
    addEventListener("resize", () => menu.matches(":popover-open") && place());
    addEventListener("scroll", () => menu.matches(":popover-open") && place(), { passive: true });
    filter.addEventListener("input", look);
    list.addEventListener("change", () => {
      tell();
      if (applying) {
        const { add, remove } = changes();
        applying.disabled = !add.length && !remove.length;
      } else {
        change(values(boxes().filter((box) => box.checked)));
      }
    });
    applying?.addEventListener("click", () => {
      const what = changes();
      menu.hidePopover();
      apply(what);
    });

    // The arrows go from the filter down the list and back, and ⌘Enter applies.
    menu.addEventListener("keydown", (event) => {
      if (composing.sendingKey(event)) {
        event.preventDefault();
        applying?.click(); // Nothing happens while it is disabled.
        return;
      }
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      const stops = [filter, ...boxes().filter((box) => !box.parentElement.hidden && !box.disabled)];
      const at = stops.indexOf(document.activeElement);
      if (at < 0) return;
      event.preventDefault();
      stops[Math.max(0, Math.min(stops.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)))].focus();
    });
  };

  // Labels are `{ name, color, description }`, and those ticked are their names. Only the repository's can be.
  const LABELS = {
    className: "label-option",
    sign: "",
    key: ({ name }) => lower(name),
    value: ({ name }) => name,
    matches: ({ name }, text) => lower(name).includes(text),
    first: (labels, ticked) => {
      const on = new Set(ticked.map(lower));
      return labels.filter(({ name }) => on.has(lower(name)));
    },
    parts: ({ name, color, description }) => {
      const dot = element("i", {});
      dot.style.setProperty("--c", `#${color}`);
      const text = element("span", {});
      text.append(name);
      if (description) text.append(element("small", { textContent: description }));
      return [dot, text];
    },
    reading: "Reading its labels…",
    unreadable: "The labels couldn’t be read.",
    none: "This repository has no labels.",
    noMatch: "No label matches.",
  };
  // People are `{ login, name }`, and those ticked too: they are listed whether or not they were read, to be unticked.
  const PEOPLE = {
    className: "person-option",
    sign: /^@/, // You may type it, as in a text.
    keepsTicked: true, // Also when the others can't be read.
    key: ({ login }) => lower(login),
    value: ({ login }) => login,
    matches: ({ login, name }, text) => lower(`${login} ${name}`).includes(text),
    first: (people, ticked) => ticked.map((one) => people.find((other) => lower(other.login) === lower(one.login)) ?? one),
    parts: ({ login, name }) => {
      const text = element("span", { textContent: `@${login}` });
      if (name) text.append(" ", element("small", { textContent: name }));
      return [text];
    },
    reading: "Reading who was active here…",
    unreadable: "The people couldn’t be read.",
    none: "Nobody who was active here in the last 30 days can be picked. Type to find someone else.",
    noMatch: "Nobody matches.",
    full: "GitHub takes at most 10 assignees.",
  };

  // Who was active lately in a repository is asked once in a page. A read that failed isn't kept.
  const active = new Map();
  const ask = async (repo, text) => (await server.read(`/completions?${new URLSearchParams({ kind: "assignable", repo, q: text })}`)).found;
  const askActive = (repo) => {
    if (!active.has(repo)) active.set(repo, ask(repo, "").catch((error) => { active.delete(repo); throw error; }));
    return active.get(repo);
  };

  return {
    // `labels` resolves to `{ labels, savedAt }`, as gh-tracker answers: the latter only when they are those last read.
    labelPicker: ({ labels, ticked, apply, change }) => {
      const read = async () => {
        const { labels: items, savedAt } = await labels();
        return { items, about: savedAt ? `GitHub can’t be reached: these labels were read ${reading.relative(new Date(savedAt))}.` : "" };
      };
      picker("label-menu", LABELS, { read, ticked, apply, change });
    },
    // `repo` gives the repository to pick in, and `except` the login of someone who can't be picked.
    peoplePicker: (id, { repo, except, ticked, apply, change, most }) => {
      const others = (people) => people.filter(({ login }) => lower(login) !== lower(except?.() ?? ""));
      const read = async () => ({ items: others(await askActive(repo())), about: "" });
      const search = async (text) => others(await ask(repo(), text));
      picker(id, PEOPLE, { read, search, ticked, apply, change, most });
    },
  };
})();
