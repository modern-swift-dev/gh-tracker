// What the list and an issue's page share: the message at the bottom, where a menu goes, and the Run menu, which starts agents.
const runs = (() => {
  const toast = document.getElementById("toast");
  let toastTimer;
  const hideToast = () => {
    if (document.visibilityState === "visible") toast.hidden = true;
    else document.addEventListener("visibilitychange", () => (toastTimer = setTimeout(hideToast, 6000)), { once: true }); // You haven't seen it.
  };
  const notify = (text, isError = false) => {
    toast.textContent = text;
    toast.classList.toggle("is-error", isError);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, isError ? 12000 : 6000);
  };

  // Puts a menu under the button that opened it, or above it when there is no room.
  const placeBy = (menu, button) => {
    const rect = button.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = menu;
    const below = rect.bottom + 6;
    menu.style.top = `${Math.max(8, below + height > innerHeight ? rect.top - 6 - height : below)}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.right - width, innerWidth - width - 8))}px`;
  };

  // One shared "Run" menu, placed under whichever button opened it. Each of `buttons` is in an element that names what an
  // agent runs on, with its address on GitHub in data-url and its name in data-ref, and that has the .line3 its agents'
  // badges are in. `ask` sends a request to gh-tracker, and `started` is called once an agent did start. Returns what
  // sets up the buttons that come later.
  const setUp = ({ buttons, ask, started }) => {
    const target = "[data-ref]";
    const menu = document.getElementById("run-menu");
    const agent = document.getElementById("agent");
    try {
      const saved = localStorage.getItem("ght-agent");
      if ([...agent.options].some((o) => o.value === saved)) agent.value = saved;
    } catch {}
    agent.addEventListener("change", () => {
      try { localStorage.setItem("ght-agent", agent.value); } catch {}
    });

    let opener = null;
    const isOpen = () => menu.matches(":popover-open");
    const place = () => {
      // The list can have both pull requests and issues: only the actions for what the button is on are offered.
      menu.dataset.for = opener.dataset.for;
      for (const item of menu.querySelectorAll("[data-action]")) item.hidden = item.dataset.for !== menu.dataset.for;
      document.getElementById("run-menu-pr").textContent = opener.closest(target).dataset.ref;
      placeBy(menu, opener);
      menu.querySelector("button:not([hidden])").focus();
    };
    const add = (added) => {
      for (const button of added) {
        button.setAttribute("popovertarget", "run-menu");
        button.addEventListener("click", (event) => {
          const switching = isOpen() && opener !== button;
          opener = button;
          if (switching) {
            event.preventDefault(); // Keep the menu open and move it, instead of closing it.
            place();
          }
        });
      }
    };
    add(buttons);
    menu.addEventListener("toggle", (event) => {
      if (event.newState === "open") place();
    });
    const close = () => isOpen() && menu.hidePopover();
    addEventListener("scroll", close, { passive: true });
    addEventListener("resize", close);

    const newAction = document.getElementById("new-action");
    newAction.addEventListener("click", async () => {
      menu.hidePopover();
      const name = prompt("Name of the new action:")?.trim();
      if (!name) return;
      try {
        const { id, label, message } = await server.change("/new-action", { name, for: menu.dataset.for });
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.for = menu.dataset.for;
        button.dataset.action = id;
        button.textContent = label;
        newAction.parentElement.before(button);
        notify(message);
      } catch (error) {
        notify(error.message, true);
      }
    });

    menu.addEventListener("click", async (event) => {
      const item = event.target.closest("[data-action]");
      if (!item || !opener) return;
      const on = opener.closest(target);
      menu.hidePopover();
      // It can take minutes: getting the code, say.
      const starting = Object.assign(document.createElement("span"), { className: "badge agent-run tone-info starting", textContent: `${item.firstChild.textContent} starting…` });
      on.querySelector(".line3").append(starting);
      try {
        const { message } = await ask("/launch", { action: item.dataset.action, agent: agent.value, url: on.dataset.url });
        notify(message);
        started();
      } catch (error) {
        notify(error.message, true);
      } finally {
        starting.remove();
      }
    });
    return add;
  };

  return { notify, placeBy, setUp };
})();
