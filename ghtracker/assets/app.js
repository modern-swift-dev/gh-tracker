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
})();
