// Opening a failing check of GitHub Actions reads the end of its log, on the list and in a review.
document.addEventListener("toggle", async (event) => {
  const check = event.target;
  if (!check.matches?.(".check-log") || !check.open || "read" in check.dataset) return;
  check.dataset.read = "";
  const [shown, status] = [check.querySelector("pre"), check.querySelector("p")];
  status.textContent = "Reading its log…";
  try {
    const response = await fetch(`${check.closest("[data-review]").dataset.review}/log?job=${check.dataset.job}`);
    const { log, error } = await response.json();
    if (!response.ok) throw new Error(error);
    shown.textContent = log || "(empty)";
    shown.hidden = false;
    shown.scrollTop = shown.scrollHeight; // Why it failed is at the end.
    status.textContent = "";
  } catch (error) {
    status.textContent = error instanceof TypeError ? "gh-tracker doesn’t answer. Is it still running?" : error.message;
    delete check.dataset.read; // Opening it again tries again.
  }
}, true);
