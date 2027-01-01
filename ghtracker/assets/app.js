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
  const nameTimes = (root) => {
    for (const el of root.querySelectorAll("time.rel, time.back")) el.title = new Date(el.dateTime).toLocaleString();
  };
  nameTimes(document);

  // The data's age: amber once older than the refresh interval (with a little time to fetch),
  // red once much older, or when the last fetch failed and some of it couldn't be updated.
  const generated = document.querySelector("[data-generated]"); // None on Issues until they are fetched.
  const ttl = Number(generated?.dataset.ttl) * 1000;
  const minutes = Math.round(ttl / 60000);
  if (generated) generated.title = `Fetched ${new Date(generated.dateTime).toLocaleString()}. Fetched again every ${minutes} minute${minutes === 1 ? "" : "s"} while this page is open.`;
  const updateTimes = () => {
    for (const el of document.querySelectorAll("time.rel")) el.textContent = relative(new Date(el.dateTime));
    for (const el of document.querySelectorAll("time.back")) el.textContent = snoozing.when(new Date(el.dateTime)); // From snoozing.js.
    if (!generated) return;
    const age = Date.now() - new Date(generated.dateTime);
    const stale = "failed" in generated.dataset || age > Math.max(60 * 60 * 1000, 2 * ttl);
    generated.classList.toggle("age-stale", stale);
    generated.classList.toggle("age-old", !stale && age > ttl + 2 * 60 * 1000);
  };
  updateTimes();
  setInterval(updateTimes, 60 * 1000);

  const ROW = "[data-ref]"; // Of whatever the view lists.

  // Filtering: free-text search combined with an optional lane picked from the tiles.
  const input = document.getElementById("q");
  const empty = document.getElementById("empty");
  const tiles = [...document.querySelectorAll(".tile")];
  const lanes = [...document.querySelectorAll(".lane")];
  // Both stay in the address, so they are still there after a reload.
  const address = new URLSearchParams(location.search);
  input.value = address.get("q") ?? "";
  let focusedLane = lanes.find((lane) => lane.dataset.lane === address.get("section"))?.dataset.lane ?? null;
  const keepInAddress = () => {
    const url = new URL(location.href);
    for (const [name, value] of [["q", input.value], ["section", focusedLane]]) value ? url.searchParams.set(name, value) : url.searchParams.delete(name);
    try { if (url.href !== location.href) history.replaceState(null, "", url); } catch {} // Safari refuses more than 100 in a few seconds.
  };

  // Stacks you fold stay folded across reloads. Remembered by each of their pull requests, so a stack stays
  // folded as its bottom ones are merged and new ones are put on top. Unfolding it forgets them all.
  const readFolded = () => { try { return new Set(JSON.parse(localStorage.getItem("ght-stacks-folded")) || []); } catch { return new Set(); } };
  let foldedRefs = readFolded();
  const stackRefs = (stack) => [...stack.querySelectorAll(ROW)].map((row) => row.dataset.ref);
  const isStackFolded = (stack) => stackRefs(stack).some((ref) => foldedRefs.has(ref));

  // A parent's sub-issues fold under Blocked, where they start folded, so what is remembered is the parents you unfolded.
  const readUnfolded = () => { try { return new Set(JSON.parse(localStorage.getItem("ght-parents-unfolded")) || []); } catch { return new Set(); } };
  const unfoldedParents = readUnfolded();
  const isFolded = (group) => group.matches(".stack") ? isStackFolded(group) : group.matches(".folds") && !unfoldedParents.has(group.dataset.parent);
  const setFolds = (root) => {
    for (const group of root.querySelectorAll(".stack, .family.folds")) group.querySelector("details").open = !isFolded(group);
  };
  setFolds(document);
  // A click on a group's header, before it toggles: only your own clicks are remembered, not the filter's unfolding.
  document.addEventListener("click", (event) => {
    const details = event.target.closest("summary")?.parentElement;
    const group = details?.parentElement;
    if (group?.matches(".stack")) {
      foldedRefs = readFolded(); // Another tab may have folded others since.
      for (const ref of stackRefs(group)) details.open ? foldedRefs.add(ref) : foldedRefs.delete(ref);
      try { localStorage.setItem("ght-stacks-folded", JSON.stringify([...foldedRefs])); } catch {}
    } else if (group?.matches(".family.folds") && !event.target.closest("a")) { // The parent's title or number open it and fold nothing.
      const parents = readUnfolded(); // Another tab may have unfolded others since.
      for (const set of [parents, unfoldedParents]) details.open ? set.delete(group.dataset.parent) : set.add(group.dataset.parent);
      try { localStorage.setItem("ght-parents-unfolded", JSON.stringify([...parents])); } catch {}
    }
  });

  // A long section that starts folded comes without its rows (see render_list.py): data-rows has their address until they
  // are there. Each is asked for once, and again when you say so after it failed.
  const requested = new Set(); // The sections whose rows were asked for.
  const load = async (lane) => {
    if (!lane.dataset.rows || requested.has(lane)) return;
    requested.add(lane);
    const left = lane.querySelector(".left-out");
    const [note, button] = [left.querySelector("p"), left.querySelector("button")];
    const say = (text, label = "", act = null) => {
      note.textContent = text;
      button.textContent = label;
      button.hidden = !label;
      button.onclick = act;
    };
    say("Loading…");
    try {
      const { rows, isStale } = await server.read(lane.dataset.rows);
      if (isStale) {
        say("This changed since the page was loaded.", "Show new data", () => reload());
        return offerNewData();
      }
      lane.querySelector("ul").innerHTML = rows; // Written by render.py or render_issues.py.
      delete lane.dataset.rows;
      left.remove();
      nameTimes(lane);
      updateTimes();
      setFolds(lane);
      addRunButtons(lane.querySelectorAll(".run"));
      if (input.value) apply();
      restoreFocus(); // It may have been on one of these.
    } catch (error) {
      say(error.message, "Try again", () => {
        requested.delete(lane);
        load(lane);
      });
    }
  };

  const apply = () => {
    const term = input.value.trim().toLowerCase();
    // A pull request's or an issue's address on GitHub, whichever of its pages it is, finds that one only.
    const [, repo, number] = term.match(/^(?:https?:\/\/)?[^/\s]+\/([^/\s]+\/[^/\s]+)\/(?:pull|issues)\/(\d+)/) ?? [];
    const matches = (item, ref = item.dataset.ref) => (repo ? ref.toLowerCase() === `${repo}#${number}` : item.dataset.search.includes(term));
    let anyVisible = false;
    for (const lane of lanes) {
      const laneMatches = !focusedLane || lane.dataset.lane === focusedLane;
      const isLeftOut = "rows" in lane.dataset;
      if (isLeftOut && term) load(lane);
      // How many rows the text shows, once the section is. Until its rows are there, it says how many it has.
      let found = isLeftOut ? Number(lane.querySelector(".pill").textContent) : 0;
      // Each item of a lane is a row or a group of rows. A stack is shown whole when any of its rows matches. A parent's
      // sub-issues show those that match, or all of them when the parent does.
      for (const group of lane.querySelectorAll(":scope > ul > li")) {
        const isGroup = !group.matches(ROW);
        const rows = isGroup ? [...group.querySelectorAll(ROW)] : [group];
        const hits = term ? rows.filter((row) => matches(row)) : rows;
        const isWhole = group.matches(".stack") ? hits.length > 0 : group.matches(".family") && matches(group, group.dataset.parent);
        const kept = isWhole ? rows : hits;
        for (const row of rows) row.hidden = !kept.includes(row);
        const show = laneMatches && kept.length > 0;
        group.hidden = !show;
        // A folded group unfolds while the filter's text matches it, and folds again once it's cleared.
        if (isGroup) group.querySelector("details").open = (show && !!term) || !isFolded(group);
        found += kept.length;
      }
      const visible = laneMatches ? found : 0;
      lane.querySelector(".pill").textContent = found;
      tiles.find((tile) => tile.dataset.lane === lane.dataset.lane).querySelector(".count").textContent = found;
      lane.hidden = visible === 0;
      if (visible && (term || focusedLane)) lane.open = true;
      anyVisible ||= visible > 0;
    }
    empty.hidden = anyVisible || lanes.length === 0;
    for (const tile of tiles) tile.setAttribute("aria-pressed", String(tile.dataset.lane === focusedLane));
    ticking.sync(); // What the filter hides isn't ticked anymore.
    keepInAddress();
  };
  if (input.value || focusedLane) apply();
  else keepInAddress(); // A section that emptied since isn't focused once it fills again.
  // A long section loads its rows once it is unfolded: by you, a tile, the filter or the address.
  for (const lane of lanes) {
    lane.addEventListener("toggle", () => lane.open && load(lane));
    if (lane.open) load(lane);
  }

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
  const clearFilter = () => {
    input.value = "";
    focusedLane = null;
    input.blur();
    apply();
  };
  document.getElementById("clear-filter").addEventListener("click", clearFilter);
  const isOverlaid = () => !!document.querySelector(":popover-open:not(#tip), dialog[open]"); // A menu or a dialog is open.
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && !event.target.matches("#q, textarea")) {
      event.preventDefault();
      input.focus();
    } else if (event.key === "Escape" && !isOverlaid()) { // Else it closes that.
      clearFilter();
    }
  });

  // The rows you can see: not filtered out, nor in a folded section or group.
  const visibleRows = () => [...document.querySelectorAll(`main ${ROW}`)].filter((row) => !row.closest("[hidden], details:not([open])"));
  const titleOf = (row) => row.querySelector(".line1 > .title");
  const bringOnScreen = (row) => {
    const { top, bottom } = row.getBoundingClientRect();
    const edge = innerHeight - (document.querySelector(".dock")?.offsetHeight ?? 0); // What to do with ticked issues covers the bottom.
    if (top < 0) scrollBy(0, top);
    else if (bottom > edge) scrollBy(0, Math.min(bottom - edge, top));
  };
  const goTo = (row) => {
    titleOf(row).focus({ preventScroll: true });
    bringOnScreen(row);
  };
  const focusedRow = () => document.activeElement?.closest(ROW);
  const step = (by) => {
    const rows = visibleRows();
    const at = rows.indexOf(focusedRow());
    const next = rows.at(at < 0 ? (by > 0 ? 0 : -1) : Math.max(at + by, 0));
    if (next) goTo(next);
  };
  // Snoozing moves the row away: the focus goes to the next one, or to the one before the last.
  const leave = (row) => {
    const rows = visibleRows();
    const at = rows.indexOf(row);
    const next = rows[at + 1] ?? rows[at - 1];
    if (next) goTo(next);
  };
  const snoozeOrWake = () => {
    const row = focusedRow();
    const button = row?.querySelector(".snooze, .wake");
    if (!button || button.disabled) return;
    button.click(); // Snooze opens its menu: the row only moves once you pick there.
    if (button.matches(".wake")) leave(row);
  };
  const shortcuts = document.getElementById("shortcuts");
  const showShortcuts = () => shortcuts.showModal();
  for (const button of document.querySelectorAll(".opens-keys")) button.addEventListener("click", showShortcuts);
  const keys = new Map([
    ["j", () => step(1)],
    ["k", () => step(-1)],
    ["s", snoozeOrWake],
    ["m", () => focusedRow()?.querySelector(".merge-button")?.click()],
    ...[...document.querySelectorAll(".view")].map((view, at) => [String(at + 1), () => view.click()]), // In the order of the switch.
    ["?", showShortcuts],
  ]);
  const TYPED_IN = "input:not([type=checkbox], [type=radio]), textarea, select";
  document.addEventListener("keydown", (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey || event.target.matches(TYPED_IN) || isOverlaid()) return;
    const act = keys.get(event.key);
    if (!act || (event.repeat && event.key !== "j" && event.key !== "k")) return;
    event.preventDefault();
    act();
  });

  document.querySelector(".skip").addEventListener("click", (event) => {
    const [first] = visibleRows();
    if (!first) return; // The link goes to where they would be.
    event.preventDefault();
    goTo(first);
  });

  // The row whose title has the focus keeps it across reloads, and when you come back from its review or its issue. The
  // page only scrolls to it if it was on screen when you left: you may have scrolled away.
  let leftRow = null;
  let nextComment = null; // The one that waited once you replied to another of its row: it keeps the focus likewise.
  const goToComment = (comment) => {
    (comment.querySelector("form:not([hidden]) textarea, .reply") ?? comment.querySelector(".comment")).focus({ preventScroll: true });
    bringOnScreen(comment);
  };
  try { leftRow = JSON.parse(sessionStorage.getItem("ght-row")); } catch {}
  addEventListener("pagehide", () => {
    const comment = nextComment?.contains(document.activeElement) ? nextComment.querySelector(".comment").getAttribute("href") : null;
    const row = (comment || document.activeElement?.matches(".line1 > .title")) && focusedRow();
    try {
      if (!row) return sessionStorage.removeItem("ght-row");
      const { top, bottom } = row.getBoundingClientRect();
      sessionStorage.setItem("ght-row", JSON.stringify({ ref: row.dataset.ref, comment, wasOnScreen: bottom > 0 && top < innerHeight }));
    } catch {}
  });
  const restoreFocus = () => {
    const row = leftRow && document.activeElement === document.body && visibleRows().find((each) => each.dataset.ref === leftRow.ref);
    if (!row) return;
    const { wasOnScreen } = leftRow;
    const comment = leftRow.comment && [...row.querySelectorAll(".comment")].find((each) => each.getAttribute("href") === leftRow.comment)?.parentElement;
    leftRow = null;
    if (comment) {
      row.querySelector(".comments-toggle").click();
      goToComment(comment);
    } else {
      titleOf(row).focus({ preventScroll: true });
    }
    if (!wasOnScreen) return;
    if (document.readyState === "complete") bringOnScreen(comment || row);
    else addEventListener("pageshow", () => setTimeout(() => bringOnScreen(comment || row)), { once: true }); // Once the browser put the page back where it was.
  };

  // The period is applied by the server, so picking one reloads the page with it.
  const days = document.getElementById("days");
  days.addEventListener("change", (event) => {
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

  // Going back to the list, the browser puts the controls as you left it, not as the page uses them.
  addEventListener("pageshow", () => {
    for (const box of document.querySelectorAll('.filters input[type="checkbox"]')) box.checked = box.defaultChecked;
    for (const option of days.options) option.selected = option.defaultSelected;
  });

  // The statistics are folded until you unfold them, and stay as you leave them across reloads.
  const stats = document.getElementById("stats");
  try {
    if (stats && localStorage.getItem("ght-stats") === "open") stats.open = true;
  } catch {}
  stats?.addEventListener("toggle", () => {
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
  const initialRepos = repoBoxes.filter((box) => box.defaultChecked).map((box) => box.value).join("\n"); // Safari may have put your last picks back already.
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
  // reloads without them when the menu closes. Whoever isn't in the menu yet shows.
  const authorMenu = document.getElementById("author-menu");
  if (authorMenu) {
    const authorButton = document.getElementById("authors");
    const authorAll = document.getElementById("author-all");
    const authorBoxes = [...authorMenu.querySelectorAll('input[name="author"]')];
    const hiddenAuthors = () => authorBoxes.filter((box) => !box.checked).map((box) => box.value);
    const syncAll = () => {
      const ticked = authorBoxes.filter((box) => box.checked).length;
      authorAll.checked = ticked === authorBoxes.length;
      authorAll.indeterminate = ticked > 0 && ticked < authorBoxes.length;
    };
    syncAll();
    addEventListener("pageshow", syncAll); // After the boxes are put back, above.
    const initialAuthors = authorBoxes.filter((box) => !box.defaultChecked).map((box) => box.value).join("\n"); // As above.
    authorAll.addEventListener("change", () => {
      for (const box of authorBoxes) box.checked = authorAll.checked;
      syncAll();
    });
    for (const box of authorBoxes) box.addEventListener("change", syncAll);
    document.getElementById("author-done").addEventListener("click", () => authorMenu.hidePopover());
    authorMenu.addEventListener("toggle", (event) => {
      if (event.newState === "open") {
        placeUnder(authorMenu, authorButton);
      } else if (hiddenAuthors().join("\n") !== initialAuthors) {
        const url = new URL(location.href);
        url.searchParams.delete("hide-author");
        for (const author of hiddenAuthors()) url.searchParams.append("hide-author", author);
        location.assign(url);
      }
    });
  }

  // Line-3 toggles open the panel of failing checks or unanswered comments under their row.
  // A listener on the document also serves the rows that come later.
  const onClick = (selector, act) => {
    document.addEventListener("click", (event) => {
      const button = event.target.closest(selector);
      if (button && !button.disabled) act(button);
    });
  };
  onClick(".toggle[aria-controls]", (toggle) => {
    const panel = document.getElementById(toggle.getAttribute("aria-controls"));
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
  });

  const toast = document.getElementById("toast");
  const { notify } = runs; // From run.js.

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
  let newData = false; // Fetched, not shown yet.
  const offerNewData = () => {
    busy(false);
    newData = true;
    refreshLabel.textContent = "Show new data";
  };
  refresh.addEventListener("click", async () => {
    if (newData) return reload();
    busy(true);
    try {
      await server.change("/refresh");
      showNewData();
    } catch (error) {
      notify(error.message, true);
      busy(false);
    }
  });

  // What you asked gh-tracker for, such as starting an agent, and it hasn't answered yet: it may have to say why not.
  let asked = 0;
  const ask = async (path, body) => {
    asked++;
    try {
      return await server.change(path, body);
    } finally {
      asked--;
    }
  };
  // Reloads the page to show what you did, and says `problem` once it has. What you asked for and hasn't answered yet, such
  // as an agent that is starting, comes first: only this page can say why it failed. The page then catches up by itself.
  const reload = (problem = "") => {
    if (replies?.holds()) {
      offerNewData();
      return notify(problem || "You’re replying to a comment: send it or close the box, then the list can be brought up to date.", !!problem);
    }
    if (asked) {
      offerNewData();
      return notify(problem || "An agent is still starting, or something else you asked for isn’t done: the list is brought up to date after that.", !!problem);
    }
    try { problem && sessionStorage.setItem("ght-notice", problem); } catch {}
    location.reload();
  };
  addEventListener("ght-changed", (event) => { // From merge.js.
    event.preventDefault();
    reload();
  });
  ticking.setUp({ ask, reload }); // From ticking.js.
  // The page only reloads by itself when nothing you are doing would be lost: a filter, a section you focused, a menu, a
  // dialog, comments, checks or a log you opened, a reply you are writing, issues you ticked, something you asked for, a
  // long section you unfolded that doesn't have its rows, or a message you are reading. An open tip doesn't count: it shows
  // again after the reload.
  const isIdle = () =>
    !input.value && document.activeElement !== input && !focusedLane && !asked && toast.hidden && !ticking.holds() && !replies?.holds() &&
    !document.querySelector(":popover-open:not(#tip), dialog[open], .panel:not([hidden]), .lane[open] .left-out");
  // Newer data, or a failed fetch to report. The button offers it until you're done.
  const showNewData = () => {
    if (isIdle()) return location.reload();
    offerNewData();
  };
  // Asking for the status also makes the server fetch again once the data is older than the refresh
  // interval. Asked every minute while the page is visible, and when you come back to it.
  const isIncomplete = "refreshing" in document.body.dataset; // A fetch is running, and the page says so.
  let checking = false;
  const check = async () => {
    if (checking) return;
    checking = true;
    try {
      for (;;) {
        const status = await (await server.get("/status")).json();
        if (newData || !status.refreshing) {
          // Something changed what the list shows, an agent started or ended since the page was made, or notifications work again or stopped to.
          const { stamp, running, problem } = document.body.dataset;
          if (newData || isIncomplete || status.stamp !== stamp || status.running !== running || status.problem !== problem) showNewData();
          else busy(false);
          return;
        }
        busy(true);
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    } catch {
      // The server is gone; the next check tries again.
    } finally {
      checking = false;
    }
  };
  if (isIncomplete) busy(true);
  if (isIncomplete || document.body.dataset.problem) check(); // You may have solved the problem since the server met it.
  setInterval(() => document.visibilityState === "visible" && check(), 60 * 1000);
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && check());

  // Buttons that change a pull request's row, and reload the page to show it: also when GitHub refused or its answer was
  // lost, as the row was read again.
  const showChange = (error, button) => {
    if (!(error instanceof server.NoAnswer)) return reload(error.message);
    sayNotDone(error, button); // There is no page to reload.
  };
  const sayNotDone = (error, button) => {
    notify(error.message, true);
    button.disabled = false;
  };
  const changeRow = async (button, path, whenNotDone, more = {}) => {
    button.disabled = true;
    try {
      await ask(path, { url: button.closest(ROW).dataset.url, shown: button.dataset.shown, ...more }); // What the row says may not be so anymore.
      reload();
    } catch (error) {
      whenNotDone(error, button);
    }
  };
  const onRowButton = (selector, path, whenNotDone, confirmation) => {
    onClick(selector, (button) => {
      if (confirmation && !confirm(confirmation(button, button.closest(ROW).dataset.ref))) return;
      changeRow(button, path, whenNotDone);
    });
  };
  snoozing.setUp((button, picked) => {
    leave(button.closest(ROW));
    changeRow(button, "/snooze", sayNotDone, picked); // GitHub has no part in this one and the next: nothing was read again.
  });
  onRowButton(".wake", "/wake", sayNotDone);
  onRowButton(".ask-again", "/ask-again", showChange, (button, ref) => `Ask ${JSON.parse(button.dataset.shown).map((login) => `@${login}`).join(", ")} on GitHub to review ${ref} again?`);

  onClick(".rerun", async (button) => {
    button.disabled = true;
    try {
      const { problem } = await ask(`${button.closest(ROW).dataset.review}/rerun`);
      reload(problem);
    } catch (error) {
      showChange(error, button);
    }
  });

  // Reply, under each comment that waits. What it takes to write isn't loaded with the page: only once you first reply.
  const WRITING = ["writing.css", "reading.js", "composing.js", "attaching.js", "completing.js", "writing.js", "replying.js"]; // Those not loaded yet, in order.
  let replies = null; // From replying.js, once it is there.
  let loading = null;
  const loadWriting = () => (loading ??= (async () => {
    for (; WRITING.length; WRITING.shift()) {
      const address = `/assets/${WRITING[0]}`;
      const part = WRITING[0].endsWith(".css")
        ? Object.assign(document.createElement("link"), { rel: "stylesheet", href: address })
        : Object.assign(document.createElement("script"), { src: address });
      await new Promise((resolve, reject) => {
        part.onload = resolve;
        part.onerror = () => reject(new server.NoAnswer());
        document.head.append(part);
      });
    }
    replies = replying;
  })().finally(() => (loading = null)));
  // Your reply was sent, and what it was about was read again. `next` is another comment of the row that waits; without one,
  // the row itself may be gone. The focus stays where it is when you went on elsewhere meanwhile.
  const replied = (row, next, isStillThere) => {
    if (isStillThere && next) {
      nextComment = next;
      goToComment(next);
    } else if (isStillThere) {
      const rows = visibleRows();
      const at = rows.indexOf(row);
      goTo(rows[at + 1] ?? rows[at - 1] ?? row);
    }
    reload();
  };
  onClick(".reply", async (button) => {
    try {
      await loadWriting();
      await replies.open(button, replied);
    } catch (error) {
      notify(error.message, true);
    }
  });
  // What you typed right before you reloaded the page: composing.js makes sure that it is saved.
  try {
    if (JSON.parse(sessionStorage.getItem("ght-left"))?.page === location.pathname) loadWriting().catch(() => {});
  } catch {}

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

  restoreFocus(); // Once the statistics are as you left them, which moves the rows.

  // Once it started, it shows running on its row when the message is gone.
  const addRunButtons = runs.setUp({ buttons: document.querySelectorAll(".run"), ask, started: () => setTimeout(check, 6000) });
})();
