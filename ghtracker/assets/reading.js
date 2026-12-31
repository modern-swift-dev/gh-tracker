// What a review's page and an issue's share: times, what GitHub rendered, what was said and the way back to the list.
const reading = (() => {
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

  // Remembered by this browser, or by this tab only. Works without storage too.
  const remember = (storage, key, value) => { try { value === null ? storage.removeItem(key) : storage.setItem(key, value); } catch {} };
  const recall = (storage, key) => { try { return storage.getItem(key); } catch { return null; } };

  // The list you came from, as you left it, also by way of other reviews and issues. Null when you opened this page directly.
  const listAddress = (() => {
    const from = document.referrer ? new URL(document.referrer) : null;
    if (from?.origin !== location.origin) remember(sessionStorage, "ght-list", null);
    else if (from.pathname === "/") remember(sessionStorage, "ght-list", from.pathname + from.search);
    return recall(sessionStorage, "ght-list");
  })();

  const hideBots = (hidden) => document.body.classList.toggle("without-bots", hidden);
  hideBots(recall(localStorage, "ght-review-bots") === "hidden");
  document.addEventListener("click", (event) => {
    if (event.target.closest("#toggle-bots")) remember(localStorage, "ght-review-bots", hideBots(!document.body.classList.contains("without-bots")) ? "hidden" : null);
  });

  return { relative, updateTimes, remember, recall, listAddress };
})();
