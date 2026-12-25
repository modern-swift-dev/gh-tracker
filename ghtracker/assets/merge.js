// Merging a pull request, with those under it in its stack, on the list and in a review: they are read again on GitHub,
// which gives what to confirm. Also moving one off a merged branch.
(() => {
  const SILENT = "gh-tracker doesn’t answer. Is it still running?";
  const dialog = document.createElement("dialog");
  dialog.className = "box merging";
  dialog.setAttribute("aria-label", "Merge");
  document.body.append(dialog);
  let address; // Of the pull request to merge.
  let isSending = false; // A merge or a move, which nothing here can stop.

  const ask = async (part, options) => {
    let response;
    try {
      response = await fetch(`${address}/${part}`, options);
    } catch {
      throw new Error(SILENT);
    }
    const answer = await response.json();
    if (!response.ok) throw new Error(answer.error);
    return answer;
  };
  const send = (part, body) => ask(part, { method: "POST", headers: { "X-GHT-Token": document.querySelector('meta[name="ght-token"]').content }, body: JSON.stringify(body) });
  const show = (text, isProblem) => {
    const said = Object.assign(document.createElement("p"), { textContent: text, className: isProblem ? "refusal" : "loading" });
    said.setAttribute("role", isProblem ? "alert" : "status");
    const buttons = Object.assign(document.createElement("p"), { className: "buttons" });
    buttons.append(Object.assign(document.createElement("button"), { type: "button", className: "button cancel", textContent: isProblem ? "Close" : "Cancel" }));
    dialog.replaceChildren(said, buttons);
  };

  document.addEventListener("click", async (event) => {
    if (event.target.closest(".merging .cancel")) return dialog.close();
    const opener = event.target.closest(".merge-button");
    if (!opener) return;
    const asked = address = opener.closest("[data-review]").dataset.review;
    const heads = opener.dataset.heads.split(","); // The latest commits you see, bottom first.
    heads[heads.length - 1] = document.querySelector("#diff .above")?.dataset.head ?? heads.at(-1);
    show("Reading it again on GitHub…");
    dialog.showModal();
    try {
      const { form } = await ask(`merge?heads=${heads}`);
      if (!dialog.open || address !== asked) return;
      dialog.innerHTML = form; // Written by render_merge.py.
      dialog.querySelector("[type=submit]").focus();
    } catch (error) {
      if (address === asked) show(error.message, true);
    }
  });

  document.addEventListener("click", async (event) => {
    const mover = event.target.closest(".move-button");
    if (!mover) return;
    address = mover.closest("[data-review]").dataset.review;
    const { from, to } = mover.dataset;
    if (!confirm(`Change the base branch of #${address.split("/").at(-1)} from ${from} to ${to}, on GitHub?\n\nCommits that were already merged may show in it again, and conflict, until you rebase it.`)) return;
    show("Changing its base branch on GitHub…");
    dialog.querySelector(".cancel").disabled = isSending = true;
    dialog.showModal();
    try {
      await send("base", { from, to });
      return location.reload();
    } catch (error) {
      show(error.message, true);
    }
    isSending = false;
    if (!dialog.open) dialog.showModal(); // As below.
  });

  dialog.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isSending) return;
    const form = event.target;
    const [submit, refusal] = [form.querySelector("[type=submit]"), form.querySelector(".refusal")];
    const body = { heads: form.dataset.heads, base: form.dataset.base, method: form.elements.method.value, deleteBranches: form.elements.deleteBranches?.checked ?? false };
    isSending = submit.disabled = form.querySelector(".cancel").disabled = true;
    submit.textContent = "Merging…";
    refusal.hidden = true;
    try {
      const { problem } = await send("merge", body);
      if (!problem) return location.reload();
      show(problem, true);
      dialog.addEventListener("close", () => location.reload());
    } catch (error) {
      refusal.textContent = error.message;
      refusal.hidden = false;
      submit.disabled = form.querySelector(".cancel").disabled = false;
      submit.textContent = "Merge on GitHub";
    }
    isSending = false;
    if (!dialog.open) dialog.showModal(); // Chrome closes it on a second Escape, whatever the page wants.
  });
  dialog.addEventListener("cancel", (event) => isSending && event.preventDefault()); // Escape doesn't stop it.
})();
