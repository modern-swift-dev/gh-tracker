// A pull request's review. The page comes empty: its diff and its description are asked for here, each on its own,
// so that reading the description from GitHub never holds up the diff.
(() => {
  const review = document.body.dataset.review;
  const $ = (id) => document.getElementById(id);

  const relative = (() => {
    const format = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
    const units = [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]];
    return (date) => {
      const seconds = (Date.now() - date) / 1000;
      for (const [unit, size] of units) if (seconds >= size) return format.format(-Math.floor(seconds / size), unit);
      return "just now";
    };
  })();
  const updateTimes = () => {
    for (const el of document.querySelectorAll("time.rel")) {
      el.title = new Date(el.dateTime).toLocaleString();
      el.textContent = relative(new Date(el.dateTime));
    }
  };
  setInterval(updateTimes, 60 * 1000);

  // Links GitHub rendered in descriptions and comments: some are relative to GitHub, and all open in a new tab.
  document.addEventListener("click", (event) => {
    const link = event.target.closest(".markdown a[href]");
    if (!link) return;
    event.preventDefault();
    const url = new URL(link.getAttribute("href"), "https://github.com/");
    if (url.protocol === "https:" || url.protocol === "http:") open(url, "_blank", "noopener");
  });

  const loadDiff = async () => {
    try {
      $("diff").innerHTML = await (await fetch(`${review}/diff`)).text(); // A problem comes as HTML too.
    } catch {
      $("diff").innerHTML = '<p class="loading">gh-tracker doesn’t answer. Is it still running?</p>';
      return;
    }
    if (location.hash) $(location.hash.slice(1))?.scrollIntoView();
  };

  const loadDetails = async () => {
    try {
      const response = await fetch(`${review}/details`);
      const parts = await response.json();
      if (!response.ok) throw new Error(parts.error);
      $("header").innerHTML = parts.header;
      $("details").innerHTML = parts.details;
    } catch (error) {
      const reason = document.createElement("p");
      reason.className = "problem reason";
      reason.textContent = error.message;
      $("details").replaceChildren(reason);
    }
    updateTimes();
  };

  updateTimes();
  loadDiff();
  loadDetails();
})();
