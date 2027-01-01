// The menu that every Snooze button of the list opens, and when a snoozed one comes back.
const snoozing = (() => {
  const menu = document.getElementById("snooze-menu");
  const choices = menu.querySelector("[role=menu]");
  const form = menu.querySelector("form");
  const day = form.querySelector("input");
  const clock = () => new Date().toTimeString().slice(0, 5); // As "09:05".
  const midnight = (date, later = 0) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + later);

  let opener = null;
  const offered = () => [...choices.querySelectorAll("button:not([hidden])")];
  const place = () => runs.placeBy(menu, opener); // From run.js.
  const showChoices = () => {
    menu.querySelector(".menu-pr").textContent = opener.closest("[data-ref]").dataset.ref;
    for (const item of choices.querySelectorAll("[data-last]")) item.hidden = clock() > item.dataset.last;
    choices.hidden = false;
    form.hidden = true;
  };
  const showDay = () => {
    const first = midnight(new Date(), clock() < form.dataset.start ? 0 : 1); // Today until the time it ends at.
    day.min = [first.getFullYear(), first.getMonth() + 1, first.getDate()].map((part) => String(part).padStart(2, "0")).join("-");
    day.value = "";
    choices.hidden = true;
    form.hidden = false;
    place();
    day.focus();
  };

  // On the document, which also serves the rows that come later. The button's popovertarget opens the menu after this.
  document.addEventListener("click", (event) => {
    const button = event.target.closest(".snooze");
    if (!button || button.disabled) return;
    const isMoving = menu.matches(":popover-open") && opener !== button;
    opener = button;
    if (!isMoving) return;
    event.preventDefault(); // It stays open, under this one.
    showChoices();
    place();
    offered()[0].focus();
  });
  menu.addEventListener("beforetoggle", (event) => event.newState === "open" && showChoices()); // The first choice then gets the focus.
  menu.addEventListener("toggle", (event) => event.newState === "open" && place());
  const follow = () => menu.matches(":popover-open") && place();
  addEventListener("scroll", follow, { passive: true });
  addEventListener("resize", follow);

  const STEPS = { ArrowDown: (at) => at + 1, ArrowUp: (at) => at - 1, Home: () => 0, End: () => -1 };
  choices.addEventListener("keydown", (event) => {
    const step = STEPS[event.key];
    if (!step) return;
    event.preventDefault();
    const items = offered();
    items.at(step(items.indexOf(document.activeElement)) % items.length).focus();
  });

  // `snooze` gets the button that opened the menu, and what was picked as gh-tracker takes it.
  const setUp = (snooze) => {
    const pick = (picked) => {
      menu.hidePopover();
      snooze(opener, picked);
    };
    choices.addEventListener("click", (event) => {
      const until = event.target.closest("button")?.dataset.until;
      if (until === "day") showDay();
      else if (until) pick({ until });
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      pick({ until: "day", day: day.value });
    });
  };

  // "tomorrow at 9:00", or "Mon, Jan 11 at 9:00".
  const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const when = (at) => {
    const now = new Date();
    const days = Math.round((midnight(at) - midnight(now)) / 86400000); // A day whose clocks change isn't 24 hours.
    const year = at.getFullYear() === now.getFullYear() ? undefined : "numeric";
    const name = days < 2 ? relative.format(days, "day") : at.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", year });
    return `${name} at ${at.getHours()}:${String(at.getMinutes()).padStart(2, "0")}`;
  };
  return { setUp, when };
})();
