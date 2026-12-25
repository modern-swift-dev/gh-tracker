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

  const loadDiff = async (head) => {
    const started = Date.now();
    const elapsed = setInterval(() => {
      if (Date.now() - started > 3000 && $("elapsed")) $("elapsed").textContent = ` ${Math.round((Date.now() - started) / 1000)} s`;
    }, 1000);
    try {
      $("diff").innerHTML = await (await fetch(`${review}/diff${head ? `?head=${head}` : ""}`)).text(); // A problem comes as HTML too.
    } catch {
      $("diff").innerHTML = '<p class="loading">gh-tracker doesn’t answer. Is it still running?</p>';
      return;
    } finally {
      clearInterval(elapsed);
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

  // New commits never replace the ones on screen by themselves: a line says they are there, and shows them when asked.
  const news = $("news");
  const checkNews = async () => {
    const shown = $("diff").querySelector("[data-new]")?.dataset.new;
    if (!shown) return;
    try {
      const { head, count } = await (await fetch(`${review}/news?shown=${shown}`)).json();
      news.hidden = head === shown;
      news.dataset.head = head;
      news.querySelector("span").textContent = count ? `${count} new commit${count === 1 ? "" : "s"} since you opened this.` : "New commits since you opened this.";
    } catch {
      // The server is gone; the next check tries again.
    }
  };
  news.querySelector("button").addEventListener("click", async () => {
    news.hidden = true;
    await loadDiff(news.dataset.head);
    checkNews();
  });
  setInterval(() => document.visibilityState === "visible" && checkNews(), 60 * 1000);
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && checkNews());

  updateTimes();
  Promise.all([loadDiff(), loadDetails()]).then(checkNews);
})();
