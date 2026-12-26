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

  // Stacks you fold stay folded across reloads. Remembered by each of their pull requests, so a stack stays
  // folded as its bottom ones are merged and new ones are put on top. Unfolding it forgets them all.
  let foldedRefs;
  try { foldedRefs = new Set(JSON.parse(localStorage.getItem("ght-stacks-folded")) || []); } catch { foldedRefs = new Set(); }
  const stackRefs = (stack) => [...stack.querySelectorAll(".pr")].map((row) => row.dataset.ref);
  const isFolded = (stack) => stackRefs(stack).some((ref) => foldedRefs.has(ref));
  for (const stack of document.querySelectorAll(".stack")) {
    const details = stack.querySelector("details");
    details.open = !isFolded(stack);
    // A click on the header, before it toggles: only your own clicks are remembered, not the filter's unfolding.
    details.querySelector("summary").addEventListener("click", () => {
      for (const ref of stackRefs(stack)) details.open ? foldedRefs.add(ref) : foldedRefs.delete(ref);
      try { localStorage.setItem("ght-stacks-folded", JSON.stringify([...foldedRefs])); } catch {}
    });
  }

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
        // A folded stack unfolds while the filter's text matches it, and folds again once it's cleared.
        if (group.matches(".stack")) group.querySelector("details").open = (show && !!term) || !isFolded(group);
        if (show) visible += rows.length;
      }
      lane.hidden = visible === 0;
      if (visible && (term || focusedLane)) lane.open = true;
      anyVisible ||= visible > 0;
    }
    empty.hidden = anyVisible || lanes.length === 0;
    for (const tile of tiles) tile.setAttribute("aria-pressed", String(tile.dataset.lane === focusedLane));
  };

  // Focusing a lane unfolds it, folds every other one (so they stay folded once you see them all again),
  // and scrolls to it.
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  for (const tile of tiles) {
    tile.addEventListener("click", () => {
      focusedLane = focusedLane === tile.dataset.lane ? null : tile.dataset.lane;
      if (focusedLane) for (const lane of lanes) lane.open = lane.dataset.lane === focusedLane;
      apply();
      const focused = lanes.find((lane) => lane.dataset.lane === focusedLane && !lane.hidden);
      focused?.scrollIntoView({ block: "start", behavior: motion.matches ? "auto" : "smooth" });
    });
  }
  input.addEventListener("input", apply);
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && document.activeElement !== input) {
      event.preventDefault();
      input.focus();
    } else if (event.key === "Escape" && !document.querySelector(":popover-open:not(#tip)")) { // Else it closes that menu.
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

  // So is hiding My Reviews' pull requests with failing checks.
  document.getElementById("hide-failing")?.addEventListener("change", (event) => {
    const url = new URL(location.href);
    if (event.target.checked) url.searchParams.set("failing", "hide");
    else url.searchParams.delete("failing");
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
  for (const toggle of document.querySelectorAll(".toggle[aria-controls]")) {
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

  // What to say once the page is reloaded.
  const notifyAfterReload = (text) => {
    try { sessionStorage.setItem("ght-notice", text); } catch {}
    location.reload();
  };
  try {
    const notice = sessionStorage.getItem("ght-notice");
    sessionStorage.removeItem("ght-notice");
    if (notice) notify(notice, true);
  } catch {}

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

  // Newer data, or a failed fetch to report: reload, unless you're filtering or have a menu or a dialog open;
  // then the button offers it. An open tip doesn't count: it shows again after the reload.
  const showNewData = () => {
    const idle = !input.value && document.activeElement !== input && !document.querySelector(":popover-open:not(#tip), dialog[open]");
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
          // Newer data, an agent that started or ended since the page was made, or notifications that work again or stopped to.
          const { running, problem } = document.body.dataset;
          if (waiting || status.fetched_at !== generated.dateTime || status.running !== running || status.problem !== problem) showNewData();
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
  if (waiting) busy(true);
  if (waiting || document.body.dataset.problem) check(); // You may have solved the problem since the server met it.
  setInterval(() => document.visibilityState === "visible" && check(), 60 * 1000);
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && check());

  // Buttons that change a pull request's row, and reload the page to show it: also when it wasn't done, or GitHub's
  // answer was lost, as the row was read again.
  const showChange = (error, button) => {
    if (!(error instanceof TypeError)) return notifyAfterReload(error.message);
    notify(error.message, true); // No answer: nothing changed.
    button.disabled = false;
  };
  const onRowButton = (selector, path, confirmation) => {
    for (const button of document.querySelectorAll(selector)) {
      button.addEventListener("click", async () => {
        const { url, ref } = button.closest(".pr").dataset;
        if (confirmation && !confirm(confirmation(button, ref))) return;
        button.disabled = true;
        try {
          await post(path, { url });
          location.reload();
        } catch (error) {
          showChange(error, button);
        }
      });
    }
  };
  onRowButton(".snooze", "/snooze");
  onRowButton(".wake", "/wake");
  onRowButton(".ask-again", "/ask-again", (button, ref) => `Ask ${button.dataset.names} on GitHub to review ${ref} again?`);

  for (const button of document.querySelectorAll(".rerun")) {
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const { problem } = await post(`${button.closest(".pr").dataset.review}/rerun`);
        problem ? notifyAfterReload(problem) : location.reload();
      } catch (error) {
        showChange(error, button);
      }
    });
  }

  // Tips for first-time users, one at a time, each pointing at what it explains. A tip waits until that is
  // shown on the page (a stack, say), so later visits bring the ones not seen yet. "Hide tips" stops them all,
  // and the footer's button shows them again from the start. Remembered in this browser only.
  const tip = document.getElementById("tip");
  const tipNext = document.getElementById("tip-next");
  const tips = [...document.getElementById("tips").content.querySelectorAll("section")];
  let seen;
  try { seen = new Set(JSON.parse(localStorage.getItem("ght-tips-seen")) || []); } catch { seen = new Set(); }
  const tipsOff = () => { try { return localStorage.getItem("ght-tips-off") === "1"; } catch { return false; } };
  const remember = (key, value) => { try { value === null ? localStorage.removeItem(key) : localStorage.setItem(key, value); } catch {} };
  const shown = (el) => (el.checkVisibility ? el.checkVisibility() : el.getClientRects().length > 0);
  const inView = (el) => {
    const rect = el.getBoundingClientRect();
    return rect.bottom > 0 && rect.top < innerHeight;
  };
  // What a tip points at: the first match on screen, or failing that the first one shown at all.
  const anchorOf = (section) => {
    const matches = [...document.querySelectorAll(section.dataset.anchor)].filter(shown);
    return matches.find(inView) ?? matches[0];
  };
  const unseen = () => tips.filter((section) => !seen.has(section.dataset.id) && anchorOf(section));

  let current = null; // The tip shown, and what it points at.
  const placeTip = () => {
    if (!shown(current.anchor)) return showTip(false); // Filtered or folded away: point at something else.
    const rect = current.anchor.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = tip;
    const above = rect.top - 10 - height;
    const top = rect.bottom + 10 + height > innerHeight && above >= 0 ? above : rect.bottom + 10;
    // Placed in the page rather than the window, so it scrolls along with what it points at.
    tip.style.top = `${top + scrollY}px`;
    tip.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - width - 8)) + scrollX}px`;
  };
  // Scrolls to the next tip when asked for it. Otherwise (the page loading, say) it shows the first one already
  // on screen, if any, so the page doesn't jump.
  const showTip = (scroll) => {
    current?.anchor.classList.remove("tip-target");
    const candidates = tipsOff() ? [] : unseen();
    const next = scroll ? candidates[0] : candidates.find((section) => inView(anchorOf(section)));
    current = next && { section: next, anchor: anchorOf(next) };
    if (!current) {
      if (tip.matches(":popover-open")) tip.hidePopover();
      return;
    }
    document.getElementById("tip-title").textContent = next.querySelector("h3").textContent;
    document.getElementById("tip-body").innerHTML = next.querySelector("p").innerHTML; // Written by render.py.
    tipNext.textContent = candidates.length > 1 ? "Next tip" : "Got it";
    current.anchor.classList.add("tip-target");
    if (!inView(current.anchor)) current.anchor.scrollIntoView({ block: "center" });
    if (!tip.matches(":popover-open")) tip.showPopover();
    placeTip();
  };
  tipNext.addEventListener("click", () => {
    seen.add(current.section.dataset.id);
    remember("ght-tips-seen", JSON.stringify([...seen]));
    showTip(true);
  });
  document.getElementById("tip-off").addEventListener("click", () => {
    remember("ght-tips-off", "1");
    showTip(false);
    notify("Tips hidden. “Show tips again”, at the bottom of the page, brings them back.");
  });
  document.getElementById("tips-replay").addEventListener("click", () => {
    seen.clear();
    remember("ght-tips-seen", null);
    remember("ght-tips-off", null);
    showTip(true);
  });
  // Folding a section or filtering moves what the tip points at. With no tip shown, it can also bring what a tip
  // not seen yet explains on screen, as scrolling can.
  const update = () => (current ? placeTip() : showTip(false));
  new ResizeObserver(update).observe(document.body);
  addEventListener("resize", update);
  addEventListener("scroll", () => current || showTip(false), { passive: true });
  showTip(seen.size === 0); // The first visit starts at the first tip.

  // One shared "Run" menu, placed under whichever row's button opened it.
  const menu = document.getElementById("run-menu");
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
    menu.querySelector("button").focus();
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

  const newAction = document.getElementById("new-action");
  newAction.addEventListener("click", async () => {
    menu.hidePopover();
    const name = prompt("Name of the new action:")?.trim();
    if (!name) return;
    try {
      const { id, label, message } = await post("/new-action", { name });
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.action = id;
      button.textContent = label;
      newAction.parentElement.before(button);
      notify(message);
    } catch (error) {
      notify(error.message, true);
    }
  });

  menu.addEventListener("click", async (event) => {
    const item = event.target.closest("[data-action]");
    if (!item || !opener) return;
    const row = opener.closest(".pr");
    menu.hidePopover();
    notify(`Starting “${item.firstChild.textContent}” on ${row.dataset.ref}…`);
    try {
      const { message } = await post("/launch", { action: item.dataset.action, agent: agent.value, url: row.dataset.url });
      notify(message);
      setTimeout(check, 6000); // Shows it running on its row, once the message is gone.
    } catch (error) {
      notify(error.message, true);
    }
  });
})();
