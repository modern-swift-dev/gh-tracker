// The page of one issue, which comes whole.
(() => {
  if (reading.listAddress) document.querySelector("#header .back").href = reading.listAddress;
  reading.updateTimes();
  for (const label of document.querySelectorAll(".label[data-color]")) label.style.setProperty("--c", `#${label.dataset.color}`);
})();
