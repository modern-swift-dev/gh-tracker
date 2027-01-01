// What gives a box where you write Markdown its toolbar, its preview, with attaching.js its files and with completing.js
// what `#` and `@` suggest, on a review, an issue and the form for a new one.
const writing = (() => {
  const isMac = navigator.platform.startsWith("Mac");

  // Each edit of a text gives what to replace, with what, and what to select then. All are [value, start, end] => that.
  const replaced = (from, to, text, start, end = start) => ({ from, to, text, start, end });
  // Where the run of `char` that ends, or starts, at `at` starts, or ends.
  const runStart = (value, at, char) => at - [...value.slice(0, at)].reverse().join("").match(`^\\${char}*`)[0].length;
  const runEnd = (value, at, char) => at + value.slice(at).match(`^\\${char}*`)[0].length;
  // Spaces selected with the words stay outside the marks: Markdown takes none inside.
  const trimmed = (value, start, end) => {
    const selected = value.slice(start, end);
    return selected.trim() ? [start + selected.length - selected.trimStart().length, end - (selected.length - selected.trimEnd().length)] : [start, end];
  };

  // Bold and italic: the first of `marks` is written, any of them comes off. A run of them says which: `***` is both.
  const emphasis = (marks) => (value, from, to) => {
    const [start, end] = trimmed(value, from, to);
    const selected = value.slice(start, end);
    for (const mark of marks) {
      const [char, size] = [mark[0], mark.length];
      const isThere = (run) => (size === 2 ? run >= 2 : run % 2 === 1);
      if (isThere(Math.min(start - runStart(value, start, char), runEnd(value, end, char) - end))) {
        return replaced(start - size, end + size, selected, start - size, end - size);
      }
      if (selected.length >= 2 * size && isThere(Math.min(runEnd(selected, 0, char), selected.length - runStart(selected, selected.length, char)))) {
        return replaced(start, end, selected.slice(size, -size), start, end - 2 * size);
      }
    }
    const mark = marks[0];
    return replaced(start, end, `${mark}${selected}${mark}`, start + mark.length, end + mark.length);
  };

  const linesAround = (value, start, end) => {
    const from = start && value.lastIndexOf("\n", start - 1) + 1;
    const last = end > start && value[end - 1] === "\n" ? end - 1 : end;
    const to = value.indexOf("\n", last);
    return [from, to < 0 ? value.length : to];
  };

  const longestRun = (text) => Math.max(0, ...[...text.matchAll(/`+/g)].map(([run]) => run.length));
  const FENCE = /^ {0,3}(`{3,})/;
  const codeBlock = (value, start, end) => {
    const [from, to] = linesAround(value, start, end);
    const lines = value.slice(from, to).split("\n");
    const opening = lines[0].match(FENCE)?.[1];
    if (lines.length > 1 && opening && lines.at(-1).trim() === opening) { // The fences are selected too.
      const inside = lines.slice(1, -1).join("\n");
      const place = (at) => Math.min(Math.max(at - lines[0].length - 1, from), from + inside.length);
      return replaced(from, to, inside, place(start), place(end));
    }
    const above = value.slice(0, Math.max(from - 1, 0)).split("\n").at(-1);
    const below = value.slice(to + 1).split("\n")[0];
    const around = above.match(FENCE)?.[1];
    if (from && around && below.trim() === around) {
      const at = from - above.length - 1;
      return replaced(at, to + below.length + 1, value.slice(from, to), start - above.length - 1, end - above.length - 1);
    }
    const fence = "`".repeat(Math.max(3, longestRun(value.slice(from, to)) + 1));
    return replaced(from, to, `${fence}\n${value.slice(from, to)}\n${fence}`, start + fence.length + 1, end + fence.length + 1);
  };
  const code = (value, from, to) => {
    const [start, end] = trimmed(value, from, to);
    const selected = value.slice(start, end);
    if (selected.includes("\n")) return codeBlock(value, start, end);
    // Around it, with the spaces that keep its own backticks apart.
    const space = /^`|`$/.test(selected) && value[start - 1] === " " && value[end] === " " ? 1 : 0;
    const before = start - space - runStart(value, start - space, "`");
    if (before && before === runEnd(value, end + space, "`") - end - space) {
      return replaced(start - space - before, end + space + before, selected, start - space - before, end - space - before);
    }
    const lead = runEnd(selected, 0, "`");
    if (lead && selected.length > 2 * lead && selected.length - runStart(selected, selected.length, "`") === lead) {
      let inside = selected.slice(lead, -lead);
      if (![...inside.matchAll(/`+/g)].some(([run]) => run.length === lead)) {
        if (/^ .*[^ ].* $/.test(inside)) inside = inside.slice(1, -1);
        return replaced(start, end, inside, start, start + inside.length);
      }
    }
    const fence = "`".repeat(longestRun(selected) + 1);
    const pad = /^`|`$/.test(selected) ? " " : "";
    return replaced(start, end, `${fence}${pad}${selected}${pad}${fence}`, start + fence.length + pad.length, end + fence.length + pad.length);
  };

  const link = (value, from, to) => {
    const [start, end] = trimmed(value, from, to);
    const selected = value.slice(start, end);
    if (/^(https?:\/\/|mailto:|www\.)\S+$/i.test(selected)) return replaced(start, end, `[text](${selected})`, start + 1, start + 5);
    const label = selected || "text";
    const url = start + label.length + 3;
    return replaced(start, end, `[${label}](url)`, url, url + 3);
  };

  // Changes the lines that the selection touches. `change` gets them, and gives for each where its prefix is, how long it
  // is and what takes its place.
  const onLines = (change) => (value, start, end) => {
    const [from, to] = linesAround(value, start, end);
    const lines = value.slice(from, to).split("\n");
    const changes = change(lines);
    const changed = lines.map((line, i) => line.slice(0, changes[i].at) + changes[i].add + line.slice(changes[i].at + changes[i].remove));
    // The same words, wherever their line went.
    const place = (offset) => {
      let [before, after] = [from, from];
      for (let i = 0; i < lines.length; i++) {
        const column = offset - before;
        if (column <= lines[i].length) {
          const { at, remove, add } = changes[i];
          return after + (column < at || (!add && !remove) ? column : at + add.length + Math.max(column - at - remove, 0));
        }
        before += lines[i].length + 1;
        after += changed[i].length + 1;
      }
      return offset + after - before;
    };
    return replaced(from, to, changed.join("\n"), place(start), place(end));
  };
  const KEPT = { at: 0, remove: 0, add: "" };
  const isBlank = (line, lines) => lines.length > 1 && !line.trim();

  const heading = onLines((lines) => {
    const isOn = lines.every((line) => isBlank(line, lines) || line.startsWith("### "));
    return lines.map((line) => (isBlank(line, lines) ? KEPT : { at: 0, remove: line.match(/^(#{1,6} )?/)[0].length, add: isOn ? "" : "### " }));
  });
  const quote = onLines((lines) => {
    const isOn = lines.every((line) => line.startsWith(">"));
    return lines.map((line) => (isOn ? { at: 0, remove: line.match(/^> ?/)[0].length, add: "" } : line.startsWith(">") ? KEPT : { at: 0, remove: 0, add: "> " }));
  });
  // A list's marker, after the line's indentation.
  const ITEM = /^(\s*)((?:[-*+] \[[ xX]\]|[-*+]|\d{1,9}[.)]) )?/;
  const kindOf = (marker) => (!marker ? null : marker.includes("[") ? "task" : /^\d/.test(marker) ? "numbered" : "bulleted");
  const list = (kind, markerOf) => onLines((lines) => {
    const items = lines.map((line) => line.match(ITEM));
    const isOn = lines.every((line, i) => isBlank(line, lines) || kindOf(items[i][2]) === kind);
    let number = 0;
    return lines.map((line, i) => {
      if (isBlank(line, lines)) return KEPT;
      const [, indent, marker = ""] = items[i];
      return { at: indent.length, remove: marker.length, add: isOn ? "" : markerOf(++number) };
    });
  });

  // `Enter` in a list. Null when it isn't in one, after the marker.
  const nextItem = (value, at) => {
    const [from, to] = linesAround(value, at, at);
    const line = value.slice(from, to);
    const [whole, indent, marker] = line.match(ITEM);
    if (!marker || at - from < whole.length) return null;
    if (!line.slice(whole.length).trim()) return replaced(from, to, "", from);
    const [, number, delimiter] = marker.match(/^(\d+)([.)])/) ?? [];
    const next = number ? `${Number(number) + 1}${delimiter} ` : marker.replace(/\[[xX]\]/, "[ ]");
    const added = `\n${indent}${next}`;
    return replaced(at, at, added, at + added.length);
  };

  // Where a file's Markdown goes: an image in the line, with a space where needed, a video on a line of its own.
  const placed = (value, at, markdown, isBlock) => {
    const [before, after] = [value.slice(0, at), value.slice(at)];
    if (isBlock) {
      const lead = before && "\n".repeat(Math.max(0, 2 - before.match(/\n*$/)[0].length));
      const trail = "\n".repeat(Math.max(0, 2 - after.match(/^\n*/)[0].length));
      return replaced(at, at, `${lead}${markdown}${trail}`, at + lead.length + markdown.length + 2);
    }
    const lead = /\S$/.test(before) ? " " : "";
    const trail = /^\S/.test(after) ? " " : "";
    return replaced(at, at, `${lead}${markdown}${trail}`, at + lead.length + markdown.length + trail.length);
  };
  const PICTURE = ["M2.5 3h11v10h-11z", "m3 11.5 3.25-3.25 2.75 2.75 1.75-1.75 2.75 2.75", "M10.5 6h.01"];

  // The buttons, with their icons: paths in a square of 16, drawn with a line.
  const TOOLS = [
    { name: "Heading", edit: heading, icon: ["M4 3v10M12 3v10M4 8h8"] },
    { name: "Bold", key: "b", edit: emphasis(["**", "__"]), icon: ["M4.5 3h4a2.5 2.5 0 0 1 0 5h-4zM4.5 8h4.75a2.5 2.5 0 0 1 0 5H4.5z"] },
    { name: "Italic", key: "i", edit: emphasis(["_", "*"]), icon: ["M7 3h5M4 13h5M9.5 3l-3 10"] },
    { name: "Quote", edit: quote, icon: ["M3 3v10M6.5 4.5h7M6.5 8h7M6.5 11.5h4.5"] },
    { name: "Code", key: "e", edit: code, icon: ["M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5"] },
    { name: "Link", key: "k", edit: link, icon: ["M6.75 9.25a2.5 2.5 0 0 0 3.55 0l2.45-2.45a2.5 2.5 0 0 0-3.55-3.55L8.25 4.2", "M9.25 6.75a2.5 2.5 0 0 0-3.55 0L3.25 9.2a2.5 2.5 0 0 0 3.55 3.55l.95-.95"] },
    { name: "Bulleted list", edit: list("bulleted", () => "- "), icon: ["M6.5 4h7.5M6.5 8h7.5M6.5 12h7.5", "M2.5 4h.5M2.5 8h.5M2.5 12h.5"] },
    { name: "Numbered list", edit: list("numbered", (number) => `${number}. `), icon: ["M7 4h7M7 8h7M7 12h7", "M2.25 3.25 3.25 2.5v3.75M2 10c.4-.9 2.1-.7 1.9.3-.1.7-1 1.3-1.9 2.4h2.1"] },
    { name: "Task list", edit: list("task", () => "- [ ] "), icon: ["m2 4 1.5 1.5L6.5 2.5M8.5 4.5H14M8.5 11.5H14", "M2.5 9.5H6v4H2.5z"] },
  ];

  const make = (tag, properties, ...children) => {
    const el = Object.assign(document.createElement(tag), properties);
    el.append(...children);
    return el;
  };
  const drawn = (paths) => {
    const svg = (tag, attributes) => {
      const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, value);
      return el;
    };
    const icon = svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" });
    icon.append(...paths.map((d) => svg("path", { d })));
    return icon;
  };
  // Arrows go from one to the next: only one of them is in the tab order.
  const roving = (parent, items) => {
    const stop = (on) => { for (const item of items) item.tabIndex = item === on ? 0 : -1; };
    stop(items[0]);
    parent.addEventListener("focusin", ({ target }) => stop(target));
    parent.addEventListener("keydown", (event) => {
      const at = items.indexOf(event.target);
      const to = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: items.length - 1 }[event.key];
      if (to === undefined || event.metaKey || event.ctrlKey || event.altKey) return;
      event.preventDefault();
      items.at(to % items.length).focus();
    });
  };

  // Replaces as typing does, so that `⌘Z` takes it back and what saves the box hears of it.
  const apply = (area, { from, to, text, start, end }) => {
    area.focus({ preventScroll: true });
    area.setSelectionRange(from, to);
    if (text) document.execCommand("insertText", false, text);
    else if (from !== to) document.execCommand("delete");
    area.setSelectionRange(start, end);
  };
  const edit = (area, change) => {
    if (!area.readOnly && !area.disabled) apply(area, change(area.value, area.selectionStart, area.selectionEnd));
  };

  let boxes = 0;
  // Gives `area` its toolbar, its preview, its files and its suggestions, once. `repo` says which repository the text is for,
  // empty when none is picked yet, and `number` the issue or pull request there, if there is one. A `compact` one shows its
  // toolbar while you write.
  const dress = (area, { repo, number = null, compact = false }) => {
    if (area.closest(".writing")) return;
    const box = make("div", { className: compact ? "writing compact" : "writing" });
    area.id ||= `writing-${++boxes}`;

    const tab = (name) => make("button", { type: "button", role: "tab", textContent: name });
    const [write, preview] = [tab("Write"), tab("Preview")];
    const tabs = make("div", { role: "tablist", ariaLabel: "Write or preview" }, write, preview);
    const buttons = TOOLS.map(({ name, key, edit: change, icon }) => {
      const keys = key && `${isMac ? "⌘" : "Ctrl+"}${key.toUpperCase()}`;
      const button = make("button", { type: "button", ariaLabel: name, title: keys ? `${name} (${keys})` : name }, drawn(icon));
      if (key) button.setAttribute("aria-keyshortcuts", `${isMac ? "Meta" : "Control"}+${key.toUpperCase()}`);
      button.addEventListener("click", () => edit(area, change));
      return button;
    });
    const adding = make("button", { type: "button", ariaLabel: "Add images or videos", title: "Add images or videos" }, drawn(PICTURE));
    buttons.push(adding);
    const tools = make("div", { role: "toolbar", ariaLabel: "Formatting" }, ...buttons);
    tools.setAttribute("aria-controls", area.id);
    const bar = make("div", { className: "writing-bar" }, tabs, tools);
    roving(tabs, [write, preview]);
    roving(tools, buttons);
    bar.addEventListener("mousedown", (event) => event.preventDefault()); // The box keeps the focus.
    area.before(box);
    box.append(bar, area);
    const suggesting = completing.setUp(box, area, { repo, number, apply });

    // A box that is read only takes nothing.
    const lock = () => {
      for (const button of buttons) button.disabled = area.readOnly || area.disabled;
      if (area.readOnly || area.disabled) suggesting.close();
    };
    new MutationObserver(lock).observe(area, { attributes: true, attributeFilter: ["readonly", "disabled"] });
    lock();

    let shown = null; // The preview, while it is shown.
    let asked = 0; // Only the answer about what was asked last counts.
    const select = () => {
      for (const one of [write, preview]) one.ariaSelected = String(one === (shown ? preview : write));
      tools.style.visibility = shown ? "hidden" : ""; // It keeps its place.
    };
    const render = async () => {
      const id = ++asked;
      const { pane } = shown;
      const [text, repository] = [(shown.text = area.value), (shown.repo = repo())];
      const say = (words, className = "preview-note") => pane.replaceChildren(make("p", { className, textContent: words }));
      if (!text.trim()) return say("Nothing to preview.");
      say("Rendering…");
      const answer = await server.post("/preview", { repo: repository, text }).catch(() => ({ error: server.SILENT }));
      if (id !== asked) return;
      // What GitHub rendered, which gh-tracker only gives from there: the one HTML that goes into the page from here.
      if (answer.ok) pane.innerHTML = answer.html;
      else say(answer.error, "preview-problem");
    };
    // `isAsIs` when the text is the one that was previewed: you then find your place again.
    const back = (isAsIs, isFocusing) => {
      if (!shown) return;
      const { pane, scrolled, watch } = shown;
      shown = null;
      asked++;
      clearInterval(watch);
      pane.remove();
      box.classList.remove("previewing");
      select();
      if (isFocusing) area.focus({ preventScroll: true });
      if (isAsIs) area.scrollTop = scrolled;
    };
    preview.addEventListener("click", () => {
      if (shown) return;
      suggesting.close();
      const pane = make("div", { className: "preview", role: "tabpanel", ariaLabel: "Preview", tabIndex: 0 });
      pane.style.minHeight = `${area.offsetHeight}px`;
      // Its text can change while it can't be seen, or its form be closed: then there is nothing to go back from.
      const watch = setInterval(() => {
        if (area.value !== shown.text || area.closest("[hidden], dialog:not([open])")) back(false, document.activeElement === pane);
        else if (repo() !== shown.repo) render();
      }, 100);
      shown = { pane, watch, scrolled: area.scrollTop };
      box.classList.add("previewing");
      area.after(pane);
      select();
      if (!tabs.contains(document.activeElement)) pane.focus({ preventScroll: true });
      render();
    });
    write.addEventListener("click", () => (shown ? back(true, true) : area.focus()));
    area.addEventListener("input", () => back(false, true)); // Something else wrote in it.
    select();

    // A file goes where the cursor is, or at the end of a box that never had it.
    let hasCursor = document.activeElement === area;
    area.addEventListener("focus", () => (hasCursor = true));
    const aim = () => {
      if (!hasCursor) area.setSelectionRange(area.value.length, area.value.length);
      if (!shown) area.focus({ preventScroll: true });
    };
    // A file can be ready while you write elsewhere: the focus stays there then.
    const insert = (markdown, isBlock) => {
      const isHere = box.contains(document.activeElement);
      back(false, false);
      const change = placed(area.value, area.selectionEnd, markdown, isBlock);
      if (isHere) area.focus({ preventScroll: true });
      if (isHere && document.activeElement === area) return apply(area, change);
      area.setRangeText(change.text, change.from, change.to);
      area.setSelectionRange(change.start, change.end);
      area.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const pick = attaching.setUp(box, area, { repo, aim, insert });
    adding.addEventListener("click", () => {
      aim();
      pick();
    });

    area.addEventListener("keydown", (event) => {
      if (event.isComposing || event.altKey || event.shiftKey || area.readOnly) return;
      if (isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey) {
        const tool = TOOLS.find(({ key }) => key === event.key.toLowerCase());
        if (!tool) return;
        event.preventDefault();
        edit(area, tool.edit);
      } else if (event.key === "Enter" && !event.metaKey && !event.ctrlKey && area.selectionStart === area.selectionEnd) {
        const next = nextItem(area.value, area.selectionStart);
        if (!next) return;
        event.preventDefault();
        apply(area, next);
      }
    });
    // From the toolbar and the preview, keys are still those of the box: `⌘Enter` sends, and the page's do nothing.
    box.addEventListener("keydown", (event) => {
      if (event.target === area) return;
      if (composing.sendingKey(event)) {
        event.preventDefault();
        event.stopPropagation();
        area.dispatchEvent(new KeyboardEvent("keydown", { key: event.key, metaKey: event.metaKey, ctrlKey: event.ctrlKey, bubbles: true, cancelable: true }));
      } else if (!event.metaKey && !event.ctrlKey && !event.altKey) {
        if (event.key === "Escape") event.target.blur();
        event.stopPropagation();
      }
    });
  };

  return { dress };
})();
