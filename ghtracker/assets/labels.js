// The picker of a repository's labels, on an issue's page and in the form for a new one. There is one in a page, opened
// by the button that names it.
//
// `labels` resolves to the repository's, and `ticked` gives the names ticked as it opens. With its Apply button, `apply` is
// given what you ticked and unticked, and closing it otherwise drops that. Without, `change` is given all that is ticked,
// at each tick.
const labelPicker = ({ labels, ticked, apply, change }) => {
  const menu = document.getElementById("label-menu");
  const filter = menu.querySelector("input");
  const note = menu.querySelector(":scope > p");
  const list = menu.querySelector(".pick-list");
  const applying = menu.querySelector(".label-apply");

  const boxes = () => [...list.querySelectorAll("input")];
  const names = (some) => some.map((box) => box.value);
  // `defaultChecked` is whether it was ticked as the picker opened.
  const changes = () => ({
    add: names(boxes().filter((box) => box.checked && !box.defaultChecked)),
    remove: names(boxes().filter((box) => !box.checked && box.defaultChecked)),
  });

  const element = (tag, properties) => Object.assign(document.createElement(tag), properties);
  const row = ({ name, color, description }, isTicked) => {
    const box = element("input", { type: "checkbox", value: name, defaultChecked: isTicked });
    const dot = element("i", {});
    dot.dataset.color = color;
    dot.style.setProperty("--c", `#${color}`);
    const text = element("span", {});
    text.append(name);
    if (description) text.append(element("small", { textContent: description }));
    const label = element("label", { className: "pick-option label-option" });
    label.dataset.name = name.toLowerCase();
    label.append(box, dot, text);
    return label;
  };

  const narrow = () => {
    const rows = [...list.children];
    const text = filter.value.trim().toLowerCase();
    for (const one of rows) one.hidden = !one.dataset.name.includes(text);
    note.textContent = !rows.length ? "This repository has no labels." : rows.every((one) => one.hidden) ? "No label matches." : "";
  };

  // Under the button that opened it, or over it where there is more room.
  const place = () => {
    const rect = document.querySelector('[popovertarget="label-menu"]').getBoundingClientRect();
    const below = innerHeight - rect.bottom - 14;
    const above = rect.top - 14;
    const isBelow = below >= Math.min(440, above);
    menu.style.top = isBelow ? `${rect.bottom + 6}px` : "auto";
    menu.style.bottom = isBelow ? "auto" : `${innerHeight - rect.top + 6}px`;
    menu.style.maxHeight = `${Math.max(180, Math.min(440, isBelow ? below : above))}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8))}px`;
  };

  // Only what answers the last opening shows.
  let openings = 0;
  const open = async () => {
    const opening = ++openings;
    filter.value = "";
    list.replaceChildren();
    if (applying) applying.disabled = true;
    note.textContent = "Reading its labels…";
    place();
    let found;
    try {
      found = await labels();
    } catch (error) {
      if (opening === openings) note.textContent = `The labels couldn’t be read. ${error.message}`;
      return;
    }
    if (opening !== openings) return;
    // Those ticked come first, and stay there while you tick.
    const on = new Set(ticked().map((name) => name.toLowerCase()));
    const isOn = ({ name }) => on.has(name.toLowerCase());
    list.replaceChildren(...found.filter(isOn).map((label) => row(label, true)), ...found.filter((label) => !isOn(label)).map((label) => row(label, false)));
    narrow();
    place();
  };

  menu.addEventListener("toggle", (event) => {
    if (event.newState === "open") open();
    else openings++;
  });
  addEventListener("resize", () => menu.matches(":popover-open") && place());
  addEventListener("scroll", () => menu.matches(":popover-open") && place(), { passive: true });
  filter.addEventListener("input", narrow);
  list.addEventListener("change", () => {
    if (applying) {
      const { add, remove } = changes();
      applying.disabled = !add.length && !remove.length;
    } else {
      change(names(boxes().filter((box) => box.checked)));
    }
  });
  applying?.addEventListener("click", () => {
    const what = changes();
    menu.hidePopover();
    apply(what);
  });

  // The arrows go from the filter down the labels and back, and ⌘Enter applies.
  menu.addEventListener("keydown", (event) => {
    if (composing.sendingKey(event)) {
      event.preventDefault();
      applying?.click(); // Nothing happens while it is disabled.
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const stops = [filter, ...boxes().filter((box) => !box.parentElement.hidden)];
    const at = stops.indexOf(document.activeElement);
    if (at < 0) return;
    event.preventDefault();
    stops[Math.max(0, Math.min(stops.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)))].focus();
  });
};
