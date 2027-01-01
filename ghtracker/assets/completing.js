// The issues, pull requests and people suggested as you type `#` or `@` in a box where you write Markdown, which writing.js
// sets up. gh-tracker asks GitHub for them, and posts nothing.
const completing = (() => {
  const SHOWN = 8;
  const KEPT_MS = 5 * 60 * 1000;
  const SAVED_KEPT_MS = 60 * 1000; // What is saved answers when GitHub can't be reached, which it may be again soon.
  const PAUSE_MS = 200; // In your typing, before GitHub is asked about what you typed.
  const ASKED_LENGTH = 100; // As server.py takes.
  const LOOKING = "Looking…";

  // What can be before a sign: not a letter or a slash, so that `a@b.c` and `owner/repo#12` ask for nothing.
  const BEFORE = String.raw`(?:^|[\s([{"'*_~>:,;])`;
  const SIGNS = [
    { sign: "@", kind: "people", pattern: new RegExp(`${BEFORE}@([A-Za-z0-9-]*)$`) },
    // Words of a title, with a space between them. `# ` and `##` are headings.
    { sign: "#", kind: "references", pattern: new RegExp(`${BEFORE}#((?:[^\\s#]+(?: [^\\s#]+){0,4} ?)?)$`) },
  ];

  // A fence, which can be in a quote or a list, and what ends its block: the same character, at least as many times.
  const FENCE = /^((?:\s*>)*)(?:\s*(?:[-*+]|\d{1,9}[.)])(?=\s))*\s*(`{3,}|~{3,})(.*)$/;
  const CLOSING = /^(?:\s*>)*\s*(`{3,}|~{3,})\s*$/;
  const depthOf = (line) => line.match(/^(?:\s*>)*/)[0].split(">").length - 1; // In quotes.
  // Whether `at` is in a block of code, or in code in its line.
  const isInCode = (value, at) => {
    const lines = value.slice(0, at).split("\n");
    let block = null; // Its fence and how deep in quotes it is, while in one.
    for (const line of lines) {
      if (block && depthOf(line) < block.depth) block = null; // Its quote ended.
      if (block) {
        const fence = line.match(CLOSING)?.[1];
        if (fence?.[0] === block.fence[0] && fence.length >= block.fence.length) block = null;
        continue;
      }
      const [, quote, fence, rest] = line.match(FENCE) ?? [];
      if (fence && !(fence[0] === "`" && rest.includes("`"))) block = { fence, depth: depthOf(quote) };
    }
    if (block) return true;
    let open = 0; // The length of the backticks that started code in the line, which as many end.
    for (const [, slashes, run] of lines.at(-1).matchAll(/(\\*)(`+)/g)) {
      const length = !open && slashes.length % 2 ? run.length - 1 : run.length; // One after `\` is only a backtick.
      if (!open) open = length;
      else if (length === open) open = 0;
    }
    return open > 0;
  };

  // What is being completed at the caret: its sign, where that is and the text after it. Null when nothing is.
  const wordAt = (value, caret) => {
    const line = value.slice(0, caret).split("\n").at(-1);
    for (const { sign, kind, pattern } of SIGNS) {
      const text = line.match(pattern)?.[1];
      if (text === undefined || /^\d+(?:_|[^\w-])/.test(text)) continue; // A number that is done, as in `#12.`
      const before = line.slice(0, line.length - text.length - 1);
      if (/(?:https?:\/\/|www\.)\S*$/i.test(before) || isInCode(value, caret)) return null;
      return { sign, kind, at: caret - text.length - 1, text };
    }
    return null;
  };

  const NARROW = {
    references: (found, text) => {
      if (/^\d+$/.test(text)) {
        const starting = found.filter(({ number }) => String(number).startsWith(text));
        return starting.sort((one, other) => (String(other.number) === text) - (String(one.number) === text));
      }
      const words = text.toLowerCase().split(" ").filter(Boolean);
      return found.filter(({ title }) => words.every((word) => title.toLowerCase().includes(word)));
    },
    // Those whose login starts with it come first. Each group stays in its order: the conversation's people lead.
    people: (found, text) => {
      const typed = text.toLowerCase();
      const starting = ({ login }) => login.toLowerCase().startsWith(typed);
      const holding = ({ login, name }) => login.toLowerCase().includes(typed) || name.toLowerCase().split(/\s+/).some((word) => word.startsWith(typed));
      return [...found.filter(starting), ...found.filter((person) => !starting(person) && holding(person))];
    },
  };
  const keyOf = ({ number, login }) => number ?? login;

  const lists = new Map(); // What was asked in the last five minutes, by address. A read that failed isn't kept.
  const ask = (address) => {
    let list = lists.get(address);
    if (list && Date.now() - list.since < KEPT_MS) return list;
    list = { since: Date.now(), answer: null, read: server.read(address) };
    list.read.then((answer) => {
      list.answer = answer;
      if (answer.isSaved) list.since = Date.now() - KEPT_MS + SAVED_KEPT_MS;
    }, () => lists.delete(address));
    lists.set(address, list);
    return list;
  };

  const make = (tag, properties, ...children) => {
    const el = Object.assign(document.createElement(tag), properties);
    el.append(...children);
    return el;
  };
  const svg = (tag, attributes) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, value);
    return el;
  };
  // As before a link on an issue's page: see render_issue.py.
  const RING = ["circle", { cx: 8, cy: 8, r: 6.3 }];
  const ISSUE_OPEN = [RING, ["circle", { class: "mark", cx: 8, cy: 8, r: 1.8 }]];
  const PULL = [
    ["circle", { cx: 4.5, cy: 3.8, r: 1.8 }], ["circle", { cx: 4.5, cy: 12.2, r: 1.8 }], ["circle", { cx: 11.5, cy: 12.2, r: 1.8 }],
    ["path", { d: "M4.5 5.6v4.8M11.5 10.4V6.5c0-1.5-1-2.5-2.5-2.5H8" }],
  ];
  const ICONS = {
    issue: {
      open: ["Open issue", "is-open", ISSUE_OPEN],
      completed: ["Closed issue", "is-done", [RING, ["path", { d: "m5 8.2 2.1 2.1L11 6.2" }]]],
      not_planned: ["Issue closed as not planned", "is-unknown", [RING, ["path", { d: "m5.5 10.5 5-5" }]]],
    },
    pull: {
      open: ["Open pull request", "is-open", PULL],
      draft: ["Draft pull request", "is-unknown", PULL],
      merged: ["Merged pull request", "is-done", PULL],
      closed: ["Closed pull request", "is-dropped", PULL],
    },
  };
  const ROWS = {
    references: ({ number, title, kind, state }) => {
      const [label, colour, shapes] = ICONS[kind][state];
      const icon = make("span", { className: `status ${colour}`, role: "img", ariaLabel: label, title: label });
      const drawing = svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" });
      drawing.append(...shapes.map(([tag, attributes]) => svg(tag, attributes)));
      icon.append(drawing);
      return [icon, make("span", { className: "suggested-number", textContent: `#${number}` }), make("span", { className: "suggested-title", textContent: title })];
    },
    people: ({ login, name }) => [make("span", { className: "suggested-login", textContent: `@${login}` }), make("span", { className: "suggested-name", textContent: name })],
  };

  // Where the character at `at` of a textarea is on screen, found in a copy of its text that wraps as it does.
  const COPIED = ["fontFamily", "fontSize", "fontWeight", "fontStyle", "letterSpacing", "wordSpacing", "textTransform", "textIndent", "tabSize", "lineHeight", "padding", "whiteSpace", "wordBreak", "overflowWrap"];
  const placeOf = (area, at) => {
    const style = getComputedStyle(area);
    const mark = make("span", { textContent: area.value.slice(at) });
    const copy = make("div", { className: "completions-copy", ariaHidden: "true" }, area.value.slice(0, at), mark);
    for (const property of COPIED) copy.style[property] = style[property];
    copy.style.width = `${area.clientWidth}px`;
    area.after(copy);
    const field = area.getBoundingClientRect();
    const place = {
      left: field.left + area.clientLeft + mark.offsetLeft - area.scrollLeft,
      top: field.top + area.clientTop + mark.offsetTop - area.scrollTop,
      height: parseFloat(style.lineHeight),
    };
    copy.remove();
    return place;
  };

  let boxes = 0;
  // Suggests in `area`, whose `box` is the one of writing.js. `repo` says which repository the text is for, empty when none
  // is picked yet, `number` is the issue or pull request there, if any, and `apply` writes as typing does.
  const setUp = (box, area, { repo, number, apply }) => {
    const id = `completions-${++boxes}`;
    const list = make("div", { id, role: "listbox", ariaLabel: "Suggestions" });
    const note = make("p", { role: "status" });
    // In the box: anywhere else, it would be inert while the box is in a modal dialog.
    const popup = make("div", { className: "completions", popover: "manual" }, list, note);
    box.append(popup);
    area.setAttribute("aria-autocomplete", "list");

    let word = null; // The last one completed, with whether you closed it and why GitHub couldn't be asked about it.
    let items = []; // Those shown.
    let active = 0;
    let asked = 0; // Only what is found for the latest text counts.
    let watching = null; // While it is open.
    let isComposing = false;
    const isOpen = () => popup.matches(":popover-open");

    const hide = () => {
      if (isOpen()) popup.hidePopover();
      watching?.abort();
      watching = null;
      items = [];
      list.replaceChildren();
      note.textContent = "";
      area.removeAttribute("aria-controls");
      area.removeAttribute("aria-activedescendant");
    };
    const close = () => {
      asked++;
      hide();
    };

    // Under the caret's line, from its sign, or above it without room there.
    const place = () => {
      if (!area.isConnected) return close();
      const field = area.getBoundingClientRect();
      const { left, top, height } = placeOf(area, word.at);
      if (top + height <= Math.max(field.top, 0) || top >= Math.min(field.bottom, innerHeight)) return close(); // Scrolled away.
      const view = visualViewport; // Without what a phone's keyboard covers.
      popup.style.maxHeight = "";
      const size = popup.getBoundingClientRect();
      const below = view.offsetTop + view.height - top - height - 8;
      const above = top - view.offsetTop - 8;
      const isAbove = size.height > below && above > below;
      const room = Math.max(isAbove ? above : below, 0);
      popup.style.maxHeight = `${room}px`;
      popup.style.left = `${Math.max(view.offsetLeft + 8, Math.min(left, view.offsetLeft + view.width - size.width - 8))}px`;
      popup.style.top = `${isAbove ? top - Math.min(size.height, room) - 2 : top + height + 2}px`;
    };
    const highlight = (at) => {
      active = at;
      for (const [i, row] of [...list.children].entries()) row.ariaSelected = String(i === active);
      const row = list.children[active];
      if (!row) return area.removeAttribute("aria-activedescendant");
      area.setAttribute("aria-activedescendant", row.id);
      row.scrollIntoView({ block: "nearest" });
    };
    const watch = () => {
      watching = new AbortController();
      const { signal } = watching;
      document.addEventListener("selectionchange", () => isComposing || follow(null), { signal });
      addEventListener("scroll", ({ target }) => popup.contains(target) || place(), { signal, capture: true });
      for (const resized of [window, visualViewport]) resized.addEventListener("resize", place, { signal });
    };
    const show = (found, words = "") => {
      if (!found.length && !words) return hide();
      items = found;
      list.replaceChildren(...found.map((one, i) => make("div", { id: `${id}-${i}`, role: "option" }, ...ROWS[word.kind](one))));
      note.textContent = words;
      if (!isOpen()) {
        watch();
        popup.showPopover();
      }
      area.setAttribute("aria-controls", id);
      place();
      highlight(Math.max(0, Math.min(active, items.length - 1)));
    };

    // Shows what the list read at the first sign has for the word, then adds what only GitHub finds.
    const look = async () => {
      const asking = ++asked;
      const current = word;
      const { kind, text } = current;
      const repository = repo();
      const addressOf = (q) => `/completions?${new URLSearchParams({ kind, repo: repository, ...(kind === "people" && number && !q && { number }), q })}`;
      const narrow = (found) => NARROW[kind](found, text).slice(0, SHOWN);
      // It isn't asked again for the same word.
      if (current.problem) return show(narrow(lists.get(addressOf(""))?.answer?.found ?? []), current.problem);
      let matches = [];
      try {
        const all = ask(addressOf(""));
        if (!all.answer) show([], LOOKING);
        const { found, isAll } = all.answer ?? (await all.read);
        if (asking !== asked) return;
        matches = narrow(found);
        const q = text.trim();
        // GitHub finds people who weren't active lately too: only when nobody else matches. Of a number, it only finds that
        // one. Until then, `Enter` must not pick another that starts with it.
        const isNumber = /^\d+$/.test(q);
        const isEnough = isNumber ? matches.some(({ number }) => String(number) === q) : matches.length >= (kind === "people" ? 1 : SHOWN);
        if (isEnough || !q || isAll || q.length > ASKED_LENGTH) return show(matches);
        const address = addressOf(q);
        if (!lists.get(address)?.answer) {
          if (isNumber || !matches.length) show([], LOOKING);
          else show(matches);
          await new Promise((later) => setTimeout(later, PAUSE_MS));
          if (asking !== asked) return;
        }
        const more = ask(address);
        const answer = more.answer ?? (await more.read);
        if (asking !== asked) return;
        const known = new Set(matches.map(keyOf));
        // Saved, it is all there is, whatever was asked.
        const added = (answer.isSaved ? narrow(answer.found) : answer.found).filter((one) => !known.has(keyOf(one)));
        show((isNumber ? [...added, ...matches] : [...matches, ...added]).slice(0, SHOWN));
      } catch (error) {
        if (asking !== asked) return;
        current.problem = `GitHub couldn’t be asked. ${error.message}`;
        show(matches, current.problem);
      }
    };

    // `typed` is what was just written, null when only the caret moved: that closes it once out of the word, and opens
    // nothing.
    const follow = (typed) => {
      const caret = area.selectionStart;
      const takes = document.activeElement === area && !area.readOnly && !area.disabled && !box.classList.contains("previewing") && repo();
      const here = takes && caret === area.selectionEnd ? wordAt(area.value, caret) : null;
      if (!here) return close();
      const isSame = word?.at === here.at && word.sign === here.sign;
      if (typed === null) {
        if (!isSame) return close();
        if (!isOpen()) return;
        if (word.text === here.text) return;
      } else if (!isSame || (typed === here.sign && here.at === caret - 1)) { // A sign just typed starts anew.
        word = { ...here, isDismissed: false, problem: null };
        active = 0;
        return look();
      } else if (word.isDismissed || (word.text === here.text && isOpen())) {
        return;
      }
      word.text = here.text;
      active = 0;
      look();
    };

    const pick = (one) => {
      const { at, sign } = word;
      const end = area.selectionStart;
      const named = `${sign}${keyOf(one)}`;
      const after = at + named.length + 1; // Past the space, which may be there already.
      close();
      apply(area, { from: at, to: end, text: area.value[end] === " " ? named : `${named} `, start: after, end: after });
    };

    area.addEventListener("input", (event) => event.isComposing || follow(event.data ?? ""));
    area.addEventListener("compositionstart", () => (isComposing = true));
    area.addEventListener("compositionend", ({ data }) => {
      isComposing = false;
      follow(data);
    });
    area.addEventListener("blur", close);

    // Before the box and the page: while it is open, these keys are only its own.
    box.addEventListener("keydown", (event) => {
      if (event.target !== area || !isOpen() || event.isComposing || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      if (event.key === "Escape") {
        word.isDismissed = true;
        close();
      } else if (!items.length) {
        return;
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        highlight((active + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length);
      } else if (event.key === "Enter" || event.key === "Tab") {
        pick(items[active]);
      } else {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
    }, true);

    const rowAt = ({ target }) => [...list.children].indexOf(target.closest("[role=option]"));
    popup.addEventListener("mousedown", (event) => {
      event.preventDefault(); // The box keeps the focus.
      const at = rowAt(event);
      if (!event.button && at >= 0) pick(items[at]);
    });
    popup.addEventListener("mousemove", (event) => {
      const at = rowAt(event);
      if (at >= 0 && at !== active) highlight(at);
    });

    return { close };
  };

  return { setUp };
})();
