(() => {
  // Relative timestamps, computed when the page is opened so they never go stale.
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const units = [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]];
  const relative = (date) => {
    const seconds = (Date.now() - date) / 1000;
    for (const [unit, size] of units) {
      if (seconds >= size) return rtf.format(-Math.floor(seconds / size), unit);
    }
    return "just now";
  };
  for (const el of document.querySelectorAll("time.rel")) {
    const date = new Date(el.dateTime);
    el.title = date.toLocaleString();
    el.textContent = relative(date);
  }
  const generated = document.querySelector("[data-generated]");
  if (generated && Date.now() - new Date(generated.dateTime) > 60 * 60 * 1000) document.body.classList.add("stale");

  // Filtering: free-text search combined with an optional lane picked from the tiles.
  const input = document.getElementById("q");
  const empty = document.getElementById("empty");
  const tiles = [...document.querySelectorAll(".tile")];
  const lanes = [...document.querySelectorAll(".lane")];
  let focusedLane = null;

  const apply = () => {
    const term = input.value.trim().toLowerCase();
    let anyVisible = false;
    for (const lane of lanes) {
      const laneMatches = !focusedLane || lane.dataset.lane === focusedLane;
      let visible = 0;
      for (const row of lane.querySelectorAll(".pr")) {
        const show = laneMatches && (!term || row.dataset.search.includes(term));
        row.hidden = !show;
        if (show) visible++;
      }
      lane.hidden = visible === 0;
      if (visible && (term || focusedLane)) lane.open = true;
      anyVisible ||= visible > 0;
    }
    empty.hidden = anyVisible || lanes.length === 0;
    for (const tile of tiles) tile.setAttribute("aria-pressed", String(tile.dataset.lane === focusedLane));
  };

  for (const tile of tiles) {
    tile.addEventListener("click", () => {
      focusedLane = focusedLane === tile.dataset.lane ? null : tile.dataset.lane;
      apply();
    });
  }
  input.addEventListener("input", apply);
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && document.activeElement !== input) {
      event.preventDefault();
      input.focus();
    } else if (event.key === "Escape") {
      input.value = "";
      focusedLane = null;
      input.blur();
      apply();
    }
  });

  // Line-3 toggles open the panel of failing checks or unanswered comments under their row.
  for (const toggle of document.querySelectorAll(".toggle")) {
    toggle.addEventListener("click", () => {
      const panel = document.getElementById(toggle.getAttribute("aria-controls"));
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
    });
  }

  // Talking back to the local server. The token proves the request comes from this page.
  const token = document.querySelector('meta[name="ght-token"]').content;
  const post = async (path, body = {}) => {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-GHT-Token": token },
      body: JSON.stringify(body),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `${response.status} ${response.statusText}`);
    return payload;
  };

  const toast = document.getElementById("toast");
  let toastTimer;
  const notify = (text, isError = false) => {
    toast.textContent = text;
    toast.classList.toggle("is-error", isError);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (toast.hidden = true), isError ? 12000 : 6000);
  };

  const refresh = document.getElementById("refresh");
  const refreshLabel = refresh.querySelector("span");
  refresh.addEventListener("click", async () => {
    refresh.disabled = true;
    refresh.classList.add("busy");
    refreshLabel.textContent = "Refreshing…";
    try {
      await post("/refresh");
      location.reload();
    } catch (error) {
      notify(error.message, true);
      refresh.disabled = false;
      refresh.classList.remove("busy");
      refreshLabel.textContent = "Refresh";
    }
  });

  // One shared "Run" menu, placed under whichever row's button opened it.
  const menu = document.getElementById("run-menu");
  if (!menu) return;
  const agent = document.getElementById("agent");
  try {
    const saved = localStorage.getItem("ght-agent");
    if ([...agent.options].some((o) => o.value === saved)) agent.value = saved;
  } catch {}
  agent.addEventListener("change", () => {
    try { localStorage.setItem("ght-agent", agent.value); } catch {}
  });

  let opener = null;
  const isOpen = () => menu.matches(":popover-open");
  const place = () => {
    document.getElementById("run-menu-pr").textContent = opener.closest(".pr").dataset.ref;
    const rect = opener.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = menu;
    const below = rect.bottom + 6;
    menu.style.top = `${Math.max(8, below + height > innerHeight ? rect.top - 6 - height : below)}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.right - width, innerWidth - width - 8))}px`;
    menu.querySelector("[data-action]").focus();
  };
  for (const button of document.querySelectorAll(".run")) {
    button.setAttribute("popovertarget", "run-menu");
    button.addEventListener("click", (event) => {
      const switching = isOpen() && opener !== button;
      opener = button;
      if (switching) {
        event.preventDefault(); // Keep the menu open and move it, instead of closing it.
        place();
      }
    });
  }
  menu.addEventListener("toggle", (event) => {
    if (event.newState === "open") place();
  });
  const close = () => isOpen() && menu.hidePopover();
  addEventListener("scroll", close, { passive: true });
  addEventListener("resize", close);

  menu.addEventListener("click", async (event) => {
    const item = event.target.closest("[data-action]");
    if (!item || !opener) return;
    const row = opener.closest(".pr");
    menu.hidePopover();
    notify(`Starting “${item.textContent}” on ${row.dataset.ref}…`);
    try {
      const { message } = await post("/launch", { action: item.dataset.action, agent: agent.value, url: row.dataset.url });
      notify(message);
    } catch (error) {
      notify(error.message, true);
    }
  });
})();
