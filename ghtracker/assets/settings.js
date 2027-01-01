// The settings page: changing a setting of config.env, following a repository or not, following another one, filtering them by name, and saying what the
// labels of one mean.
(() => {
  const back = document.querySelector("#header .back");
  if (reading.listAddress) back.href = reading.listAddress;

  const refusal = document.querySelector(".refusal");
  const say = (text) => {
    refusal.textContent = text;
    refusal.hidden = !text;
  };
  // Resolves to whether gh-tracker did it, and says why not.
  const send = async (address, body) => {
    say("");
    try {
      await server.change(address, body);
      return true;
    } catch (error) {
      say(error.message);
      return false;
    }
  };

  // One at a time: what you chose last is what is saved last.
  let saving = Promise.resolve();
  const save = (work) => (saving = saving.then(work));

  // A setting is saved once you leave its field, or press Enter there. Each change says which file the page knows.
  const preferences = document.querySelector(".preferences");
  const valueOf = (field) => (field.type !== "checkbox" ? field.value : field.checked ? "on" : "off");
  const setValue = (field, value) => {
    if (field.type === "checkbox") field.checked = value === "on";
    else field.value = value;
  };
  for (const field of preferences.querySelectorAll("input, select")) {
    const said = document.getElementById(`said-${field.id}`);
    const sayOf = (text, isRefused) => {
      said.textContent = text;
      said.classList.toggle("refusal", isRefused);
      field.setAttribute("aria-invalid", isRefused);
    };
    let saved = valueOf(field);
    field.addEventListener("change", () => {
      const chosen = valueOf(field);
      save(async () => {
        if (chosen === saved) return sayOf("", false);
        try {
          const { value, stamp } = await server.change("/settings/preference", { name: field.id, value: chosen, stamp: preferences.dataset.stamp });
          preferences.dataset.stamp = stamp;
          saved = value;
          if (valueOf(field) === chosen) setValue(field, value);
          // An agent picked in a Run menu before is kept in this browser, and would come first.
          if (field.id === "GHT_AGENT") try { localStorage.removeItem("ght-agent"); } catch {}
          sayOf("Saved", false);
        } catch (error) {
          // What you typed stays, for you to correct it.
          if (field.type !== "text" && valueOf(field) === chosen) setValue(field, saved);
          sayOf(error.message, true);
        }
      });
    });
  }

  const add = document.getElementById("add-repository");
  const field = document.getElementById("repository");
  const button = add.querySelector("button");
  add.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled || !field.value.trim()) return;
    button.disabled = true;
    if (await send("/settings/add", { repository: field.value })) {
      field.value = "";
      return location.reload(); // It is in the list then.
    }
    button.disabled = false;
  });

  // Without a list, when GitHub couldn't be asked and no labels were read, there is nothing more to do.
  const filter = document.getElementById("filter");
  if (!filter) return;
  const list = document.querySelector(".repositories");
  const rows = [...list.children];
  const narrow = () => {
    const text = filter.value.trim().toLowerCase();
    for (const row of rows) row.hidden = !row.dataset.repo.toLowerCase().includes(text);
    document.getElementById("no-match").hidden = rows.some((row) => !row.hidden);
  };
  filter.addEventListener("input", narrow);
  narrow(); // The browser can bring back what was typed.

  const element = (tag, properties, ...children) => {
    const made = Object.assign(document.createElement(tag), properties);
    made.append(...children);
    return made;
  };
  const meanings = document.getElementById("meanings").content;
  const titleOf = (meaning) => meanings.querySelector(`option[value="${meaning}"]`).textContent;

  // Of a repository: each label it has, with a menu of meanings, then those you said something of that it hasn't.
  const showLabels = (row, into, { labels, gone, savedAt }) => {
    const repository = { id: row.querySelector("input").dataset.id, name: row.dataset.repo };
    const items = labels.map(({ name, color, description, meaning }) => {
      const dot = element("i", {});
      dot.style.setProperty("--c", `#${color}`);
      const menu = element("select", { ariaLabel: `What ${name} means`, autocomplete: "off" }, meanings.cloneNode(true));
      menu.value = meaning;
      let saved = meaning;
      menu.addEventListener("change", () => {
        const chosen = menu.value;
        save(async () => {
          if (await send("/settings/label", { ...repository, label: name, meaning: chosen })) saved = chosen;
          else if (menu.value === chosen) menu.value = saved;
        });
      });
      const text = element("span", {}, name);
      if (description) text.append(element("small", { textContent: description }));
      return element("li", {}, dot, text, menu);
    });
    items.push(...gone.map(({ name, meaning }) => {
      const remove = element("button", { type: "button", className: "action", textContent: "Remove", ariaLabel: `Remove ${name}` });
      const item = element("li", { className: "gone" }, element("i", {}), element("span", {}, name, element("small", {
        textContent: `Renamed or deleted since. You said: ${titleOf(meaning)}.`,
      })), remove);
      remove.addEventListener("click", () => {
        remove.disabled = true;
        save(async () => {
          if (await send("/settings/forget-label", { ...repository, label: name })) item.remove();
          else remove.disabled = false;
        });
      });
      return item;
    }));
    const notes = [
      savedAt && `GitHub can’t be reached: these labels were read ${reading.relative(new Date(savedAt))}.`,
      !labels.length && "This repository has no labels.",
    ].filter(Boolean);
    into.replaceChildren(...notes.map((note) => element("p", { className: "none" }, note)), element("ul", {}, ...items));
  };

  // Its labels are asked for when you first unfold them, and again if that failed.
  list.addEventListener("toggle", async ({ target }) => {
    const into = target.querySelector("div");
    if (!target.open || into.dataset.asked) return;
    into.dataset.asked = "true";
    const say = (text) => into.replaceChildren(element("p", { className: "none", role: "status" }, text));
    say("Reading its labels…");
    const row = target.closest("li");
    const asked = new URLSearchParams({ id: row.querySelector("input").dataset.id, repo: row.dataset.repo });
    try {
      showLabels(row, into, await server.read(`/settings/labels?${asked}`));
    } catch (error) {
      delete into.dataset.asked;
      say(`The labels couldn’t be read. ${error.message}`);
    }
  }, true); // It doesn't bubble.

  list.addEventListener("change", ({ target }) => {
    if (target.type !== "checkbox") return;
    const followed = target.checked;
    save(async () => {
      const name = target.closest("li").dataset.repo;
      if (!await send("/settings/follow", { id: target.dataset.id, name, followed })) target.checked = !followed;
    });
  });
})();
