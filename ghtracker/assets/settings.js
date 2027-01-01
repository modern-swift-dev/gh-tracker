// The settings page: following a repository or not, following another one, and filtering them by name.
(() => {
  const back = document.querySelector("#header .back");
  if (reading.listAddress) back.href = reading.listAddress;

  const refusal = document.querySelector(".refusal");
  const say = (text) => {
    refusal.textContent = text;
    refusal.hidden = !text;
  };
  // Resolves to whether gh-tracker did it, and says why not.
  const send = async (address, body) => {
    say("");
    try {
      await server.change(address, body);
      return true;
    } catch (error) {
      say(error.message);
      return false;
    }
  };

  const add = document.getElementById("add-repository");
  const field = document.getElementById("repository");
  const button = add.querySelector("button");
  add.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled || !field.value.trim()) return;
    button.disabled = true;
    if (await send("/settings/add", { repository: field.value })) {
      field.value = "";
      return location.reload(); // It is in the list then.
    }
    button.disabled = false;
  });

  // Without the list, when GitHub couldn't be asked, there is nothing more to do.
  const filter = document.getElementById("filter");
  if (!filter) return;
  const rows = [...document.querySelectorAll(".repositories li")];
  const narrow = () => {
    const text = filter.value.trim().toLowerCase();
    for (const row of rows) row.hidden = !row.dataset.repo.toLowerCase().includes(text);
    document.getElementById("no-match").hidden = rows.some((row) => !row.hidden);
  };
  filter.addEventListener("input", narrow);
  narrow(); // The browser can bring back what was typed.

  // One at a time: what you ticked last is what is saved last.
  let saving = Promise.resolve();
  document.querySelector(".repositories").addEventListener("change", ({ target }) => {
    const followed = target.checked;
    saving = saving.then(async () => {
      const name = target.closest("li").dataset.repo;
      if (!await send("/settings/follow", { id: target.dataset.id, name, followed })) target.checked = !followed;
    });
  });
})();
