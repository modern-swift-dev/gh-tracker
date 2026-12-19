(() => {
  // Relative timestamps, computed in the browser and kept current every minute.
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const units = [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]];
  const relative = (date) => {
    const seconds = (Date.now() - date) / 1000;
    for (const [unit, size] of units) {
      if (seconds >= size) return rtf.format(-Math.floor(seconds / size), unit);
    }
    return "just now";
  };
  const times = [...document.querySelectorAll("time.rel")];
  for (const el of times) el.title = new Date(el.dateTime).toLocaleString();

  // The data's age: amber once older than the refresh interval (with a little time to fetch),
  // red once much older, or when the last fetch failed and some of it couldn't be updated.
  const generated = document.querySelector("[data-generated]");
  const ttl = Number(generated.dataset.ttl) * 1000;
  const minutes = Math.round(ttl / 60000);
  generated.title = `Fetched ${new Date(generated.dateTime).toLocaleString()}. Fetched again every ${minutes} minute${minutes === 1 ? "" : "s"} while this page is open.`;
  const updateTimes = () => {
    for (const el of times) el.textContent = relative(new Date(el.dateTime));
    const age = Date.now() - new Date(generated.dateTime);
    const stale = "failed" in generated.dataset || age > Math.max(60 * 60 * 1000, 2 * ttl);
    generated.classList.toggle("age-stale", stale);
    generated.classList.toggle("age-old", !stale && age > ttl + 2 * 60 * 1000);
  };
  updateTimes();
  setInterval(updateTimes, 60 * 1000);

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
      // Each item of a lane is a row or a stack of rows; a stack is shown whole when any of its rows matches.
      for (const group of lane.querySelectorAll(":scope > ul > li")) {
        const rows = group.matches(".stack") ? [...group.querySelectorAll(".pr")] : [group];
        const show = laneMatches && (!term || rows.some((row) => row.dataset.search.includes(term)));
        group.hidden = !show;
        if (show) visible += rows.length;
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

  // The period is applied by the server, so picking one reloads the page with it.
  document.getElementById("days").addEventListener("change", (event) => {
    const url = new URL(location.href);
    url.searchParams.set("days", event.target.value);
    location.assign(url);
  });

  // The statistics stay folded or unfolded across reloads.
  const stats = document.getElementById("stats");
  try {
    if (localStorage.getItem("ght-stats") === "closed") stats.open = false;
  } catch {}
  stats.addEventListener("toggle", () => {
    try { localStorage.setItem("ght-stats", stats.open ? "open" : "closed"); } catch {}
  });

  // A filter menu opens under its button.
  const placeUnder = (menu, button) => {
    const rect = button.getBoundingClientRect();
    menu.style.top = `${rect.bottom + 6}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - menu.offsetWidth - 8))}px`;
  };

  // Repository filter: tick any number of repositories; the page reloads with them when the menu closes.
  const repoMenu = document.getElementById("repo-menu");
  const repoButton = document.getElementById("repos");
  const repoAll = document.getElementById("repo-all");
  const repoBoxes = [...repoMenu.querySelectorAll('input[name="repo"]')];
  const pickedRepos = () => repoBoxes.filter((box) => box.checked).map((box) => box.value);
  const initialRepos = pickedRepos().join("\n");
  repoAll.addEventListener("change", () => {
    if (repoAll.checked) for (const box of repoBoxes) box.checked = false;
    else if (pickedRepos().length === 0) repoAll.checked = true; // "None" isn't a choice.
  });
  for (const box of repoBoxes) box.addEventListener("change", () => (repoAll.checked = pickedRepos().length === 0));
  document.getElementById("repo-done").addEventListener("click", () => repoMenu.hidePopover());
  repoMenu.addEventListener("toggle", (event) => {
    if (event.newState === "open") {
      placeUnder(repoMenu, repoButton);
    } else if (pickedRepos().join("\n") !== initialRepos) {
      const url = new URL(location.href);
      url.searchParams.delete("repo");
      for (const repo of pickedRepos()) url.searchParams.append("repo", repo);
      location.assign(url);
    }
  });

  // Author filter, on My Reviews only: every author starts ticked; untick the ones to hide. The page
  // reloads with the ticked ones when the menu closes. All of them, or none, means everyone.
  const authorMenu = document.getElementById("author-menu");
  if (authorMenu) {
    const authorButton = document.getElementById("authors");
    const authorAll = document.getElementById("author-all");
    const authorBoxes = [...authorMenu.querySelectorAll('input[name="author"]')];
    const pickedAuthors = () => {
      const ticked = authorBoxes.filter((box) => box.checked).map((box) => box.value);
      return ticked.length === authorBoxes.length ? [] : ticked;
    };
    const syncAll = () => {
      const ticked = authorBoxes.filter((box) => box.checked).length;
      authorAll.checked = ticked === authorBoxes.length;
      authorAll.indeterminate = ticked > 0 && ticked < authorBoxes.length;
    };
    syncAll();
    const initialAuthors = pickedAuthors().join("\n");
    authorAll.addEventListener("change", () => {
      for (const box of authorBoxes) box.checked = authorAll.checked;
      syncAll();
    });
    for (const box of authorBoxes) box.addEventListener("change", syncAll);
    document.getElementById("author-done").addEventListener("click", () => authorMenu.hidePopover());
    authorMenu.addEventListener("toggle", (event) => {
      if (event.newState === "open") {
        placeUnder(authorMenu, authorButton);
      } else if (pickedAuthors().join("\n") !== initialAuthors) {
        const url = new URL(location.href);
        url.searchParams.delete("author");
        for (const author of pickedAuthors()) url.searchParams.append("author", author);
        location.assign(url);
      }
    });
  }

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
  const busy = (isBusy) => {
    refresh.disabled = isBusy;
    refresh.classList.toggle("busy", isBusy);
    refreshLabel.textContent = isBusy ? "Refreshing…" : "Refresh";
  };
  let newData = false; // Fetched in the background, not shown yet.
  refresh.addEventListener("click", async () => {
    if (newData) return location.reload();
    busy(true);
    try {
      await post("/refresh");
      location.reload();
    } catch (error) {
      notify(error.message, true);
      busy(false);
    }
  });

  // Newer data, or a failed fetch to report: reload, unless you're filtering or have a menu open;
  // then the button offers it.
  const showNewData = () => {
    const idle = !input.value && document.activeElement !== input && !document.querySelector(":popover-open");
    if (idle) return location.reload();
    busy(false);
    newData = true;
    refreshLabel.textContent = "Show new data";
  };
  // Asking for the status also makes the server fetch again once the data is older than the refresh
  // interval. Asked every minute while the page is visible, and when you come back to it.
  let waiting = "refreshing" in document.body.dataset; // A fetch is running: it ends with new data or an error.
  let checking = false;
  const check = async () => {
    if (checking || newData) return;
    checking = true;
    try {
      for (;;) {
        const status = await (await fetch("/status")).json();
        if (!status.refreshing) {
          if (waiting || status.fetched_at !== generated.dateTime) showNewData();
          return;
        }
        waiting = true;
        busy(true);
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    } catch {
      // The server is gone; the next check tries again.
    } finally {
      checking = false;
    }
  };
  if (waiting) {
    busy(true);
    check();
  }
  setInterval(() => document.visibilityState === "visible" && check(), 60 * 1000);
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && check());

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
