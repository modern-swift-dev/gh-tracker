// The page of one issue, which comes whole. Starting an agent is the one thing that can be done there.
(() => {
  if (reading.listAddress) document.querySelector("#header .back").href = reading.listAddress;
  reading.updateTimes();
  for (const label of document.querySelectorAll(".label[data-color]")) label.style.setProperty("--c", `#${label.dataset.color}`);
  if (!document.getElementById("run-menu")) return; // It couldn't be read.

  // Shows what runs on it now, without reloading the page. Those still starting stay.
  const showRuns = async () => {
    try {
      const page = new DOMParser().parseFromString(await (await server.get(location.pathname)).text(), "text/html");
      const now = page.getElementById("runs");
      const shown = document.getElementById("runs");
      if (!now) return; // It couldn't be read this time.
      now.append(...shown.querySelectorAll(".starting"));
      shown.replaceWith(now);
      reading.updateTimes();
    } catch {} // gh-tracker is gone: the page keeps what it shows.
  };
  // Once it started, it shows running when the message is gone.
  runs.setUp({ buttons: document.querySelectorAll("#header .run"), ask: server.change, started: () => setTimeout(showRuns, 6000) });
})();
