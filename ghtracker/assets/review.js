// A pull request's review. The page comes empty: its diff and its description are asked for here, each on its own,
// so that reading the description from GitHub never holds up the diff.
(() => {
  const review = document.body.dataset.review;
  const { SILENT } = server;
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

  // Remembered by this browser, or by this tab only. Works without storage too.
  const remember = (storage, key, value) => { try { value === null ? storage.removeItem(key) : storage.setItem(key, value); } catch {} };
  const make = (tag, properties, ...children) => {
    const el = Object.assign(document.createElement(tag), properties);
    el.append(...children);
    return el;
  };
  const button = (textContent, run, properties = {}) => {
    const el = make("button", { type: "button", className: "link", textContent, ...properties });
    el.addEventListener("click", run);
    return el;
  };
  const plural = (count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`;
  // An answer to a key or a button that can't do what it says, with another button at most.
  let saidTimer;
  const say = (text, ...more) => {
    $("said").replaceChildren(text, ...more);
    $("said").hidden = false;
    more[0]?.focus();
    clearTimeout(saidTimer);
    saidTimer = setTimeout(() => ($("said").hidden = true), 10 * 1000);
  };
  // For what has no place of its own to say it.
  addEventListener("unhandledrejection", ({ reason }) => reason instanceof server.NoAnswer && say(reason.message));

  const recall = (storage, key) => { try { return storage.getItem(key); } catch { return null; } };

  // The list you came from, as you left it, also by way of other reviews. Null when you opened this one directly.
  const listAddress = (() => {
    const from = document.referrer ? new URL(document.referrer) : null;
    if (from?.origin !== location.origin) remember(sessionStorage, "ght-list", null);
    else if (from.pathname === "/") remember(sessionStorage, "ght-list", from.pathname + from.search);
    return recall(sessionStorage, "ght-list");
  })();
  const linkBack = () => ($("header").querySelector(".back").href = listAddress ?? "/");
  linkBack();

  // The diff: every file's place is in the page from the start, and its lines are asked for when it's about to show.
  const diff = $("diff");
  const main = () => diff.querySelector(".diffs");
  const headShown = () => diff.querySelector(".above")?.dataset.head; // The pull request's latest commit, as shown.
  const files = () => [...diff.querySelectorAll(".file")];
  const shownFiles = () => files().filter((file) => !linkOf(file).parentElement.hidden);
  const linkOf = (file) => diff.querySelector(`.files a[href="#${CSS.escape(file.dataset.file)}"]`);
  const bodyOf = (file) => file.querySelector(".body");
  const inFiles = () => main()?.dataset.layout === "files"; // One file at a time.
  const ROW = 20; // Pixels, for what isn't drawn yet.

  const settle = (body) => {
    // The browser doesn't draw rows that are off screen: this is the room it leaves them until it does.
    for (const chunk of body.querySelectorAll(".chunk")) chunk.style.containIntrinsicSize = `auto ${chunk.dataset.rows * ROW}px`;
  };
  const isFolded = (file) => file.classList.contains("folded");
  // Those that failed are asked for again when you scroll back to them.
  const failed = new IntersectionObserver((entries) => {
    for (const { target: body, isIntersecting } of entries) {
      if (isIntersecting && body.wasLeft) {
        failed.unobserve(body);
        load(body.closest(".file"));
      }
      body.wasLeft = !isIntersecting;
    }
  });
  const load = async (file) => { // Not a folded one: most stay so.
    const body = bodyOf(file);
    if (isFolded(file)) return;
    if (!("waiting" in body.dataset) && !body.isFailed) return void colour(file); // Without waiting for it.
    body.loading ??= (async () => {
      try {
        // Its name is already percent-encoded: it can be bytes that aren't text.
        const response = await server.get(`${review}/file?${main().dataset.query}&path=${file.dataset.file}`);
        const html = await response.text();
        keepPlace(() => { // It can be above what you read.
          body.innerHTML = html;
          delete body.dataset.waiting;
          body.style.minHeight = "";
          settle(body);
          updateTimes();
          placeBoxes(file);
        });
        colour(file);
        body.isFailed = !response.ok; // It says why.
        if (body.isFailed) {
          body.loading = null; // Showing it again tries again.
          failed.observe(body);
        }
      } catch (error) {
        body.loading = null; // The same.
        if (error instanceof server.NoAnswer) say(error.message);
      }
    })();
    await body.loading;
  };
  const nearby = new IntersectionObserver((entries) => {
    for (const { isIntersecting, target } of entries) if (isIntersecting) load(target.parentElement);
  }, { rootMargin: "1500px" });

  // Colours come after the diff, from another thread: it reads each version of a file whole, and says what to colour on
  // which line. Without it, or for a file it leaves, the code stays plain.
  const COLOURS = ["comment", "keyword", "string", "number", "type"]; // As in highlight-worker.js.
  const LONGEST = 1000; // Characters. A longer line stays plain: they are rarely read, and slow to draw.
  const colouring = { worker: null, waiting: [], asked: null };
  const askNext = () => {
    if (colouring.asked) return;
    const waiting = (colouring.waiting = colouring.waiting.filter(({ file }) => file.isConnected)); // Not of a diff that is gone.
    if (!waiting.length) return;
    const first = waiting.findIndex(({ file }) => file === current); // The one on screen, before any other.
    [colouring.asked] = waiting.splice(Math.max(first, 0), 1);
    if (!colouring.worker) {
      colouring.worker = new Worker("/assets/highlight-worker.js");
      const answer = (colours) => {
        colouring.asked?.done(colours);
        colouring.asked = null;
        askNext();
      };
      colouring.worker.onmessage = ({ data }) => answer(data);
      colouring.worker.onerror = () => answer(null);
    }
    const { file, side } = colouring.asked;
    const name = file.querySelector("h3 .name").textContent.split("/").at(-1);
    colouring.worker.postMessage({ name, address: `${review}/content?${main().dataset.query}&path=${file.dataset.file}&side=${side}` });
  };
  const askColours = (file, side) => new Promise((done) => {
    colouring.waiting.push({ file, side, done });
    askNext();
  });
  const colour = async (file) => {
    const code = file.querySelector(".body > .code");
    if (!code) return;
    file.colours ??= Promise.all(["LEFT", "RIGHT"].map((side) => code.querySelector(side === "LEFT" ? ".deleted" : ".line:not(.deleted)") && askColours(file, side)));
    const [LEFT, RIGHT] = await file.colours;
    if (LEFT || RIGHT) for (const chunk of code.querySelectorAll(".chunk:not(.coloured)")) nearScreen.observe(chunk);
  };
  const nearScreen = new IntersectionObserver(async (entries) => {
    for (const { isIntersecting, target } of entries) {
      if (!isIntersecting) continue;
      nearScreen.unobserve(target);
      target.classList.add("coloured");
      const [LEFT, RIGHT] = await target.closest(".file").colours;
      for (const row of target.querySelectorAll(".line")) {
        if (row.closest(".chunk") !== target) continue; // In lines shown later, which have their own.
        const [before, after] = [...row.querySelectorAll(":scope > i")].map((el) => Number(el.dataset.n));
        // An unchanged line is the new version's, in both columns: hidden whitespace can differ in the old one.
        for (const code of row.querySelectorAll(":scope > code:not(.none)")) {
          const isOld = row.matches(".deleted") || code.matches(".deleted");
          colourLine(code, isOld ? LEFT : RIGHT, isOld ? before : after);
        }
      }
    }
  }, { rootMargin: "600px" });
  const colourLine = (code, colours, number) => {
    if (!colours || !number || code.textContent.length > LONGEST) return;
    const its = colours.tokens.subarray(colours.starts[number - 1], colours.starts[number]);
    if (!its.length) return;
    let start = 0; // Of each part of the line: changed words are apart from the others.
    const texts = [...code.childNodes].map((node) => (node.nodeName === "MARK" ? node.firstChild : node)).filter((node) => node?.nodeType === Node.TEXT_NODE);
    for (const node of texts) {
      const text = node.data;
      const parts = [];
      let done = 0;
      for (let at = 0; at < its.length; at += 3) {
        const [from, to] = [Math.max(its[at] - start, done), Math.min(its[at + 1] - start, text.length)];
        if (from >= to) continue;
        parts.push(text.slice(done, from), make("span", { className: `hl-${COLOURS[its[at + 2]]}`, textContent: text.slice(from, to) }));
        done = to;
      }
      if (parts.length) node.replaceWith(...parts, text.slice(done));
      start += text.length;
    }
  };

  // The file that keys apply to. With every file on one page, one you go to stays it until you scroll, however short. Then
  // it is the one that fills most of the screen.
  let current = null;
  let wentTo = {}; // How far the page was scrolled then, and where the file was on screen: either can change by itself.
  const stay = () => {
    const place = (wentTo = { y: scrollY, top: current.getBoundingClientRect().top, frames: scrollY ? 10 : 0 });
    const next = () => {
      if (place !== wentTo || !place.frames) return;
      putBack();
      place.frames--;
      requestAnimationFrame(next);
    };
    requestAnimationFrame(next);
  };
  // Rows only get their height once they are drawn: for a few frames, those above don't push it away.
  const putBack = () => {
    if (!current || !wentTo.frames) return;
    const moved = current.getBoundingClientRect().top - wentTo.top;
    if (Math.abs(moved) >= 1) {
      if (scrollY !== wentTo.y) return void (wentTo.frames = 0); // You scrolled.
      scrollBy(0, moved);
    }
    wentTo.y = scrollY;
  };
  const isWhereYouWent = () => {
    if (!current) return false;
    return isOnScreen(current) && (scrollY === wentTo.y || Math.abs(current.getBoundingClientRect().top - wentTo.top) < 1);
  };
  // What the address calls it: nothing for the first one at the top of the page, so that a reload stays there.
  const addressOf = (file) => (scrollY || file !== diff.querySelector(".file") ? file.dataset.file : "");
  const setCurrent = (file) => {
    current?.classList.remove("current");
    if (current) linkOf(current)?.removeAttribute("aria-current");
    current = file;
    file.classList.add("current");
    const link = linkOf(file);
    link.setAttribute("aria-current", "true");
    for (let folder = link.closest("details"); folder; folder = folder.parentElement.closest("details")) folder.open = true;
    const [at, list] = [link.getBoundingClientRect(), link.closest(".files")];
    const { top, bottom } = list.getBoundingClientRect();
    if (at.height) list.scrollTop += Math.min(at.top - top, 0) || Math.max(at.bottom - Math.min(bottom, innerHeight), 0); // Not the page.
    stay();
    writeAddress();
  };
  let addressTimer;
  const writeAddress = () => {
    clearTimeout(addressTimer);
    const isWritten = () => !current || addressOf(current) === location.hash.slice(1);
    if (isWritten()) return;
    const name = addressOf(current);
    try {
      history.replaceState(null, "", `${location.pathname}${location.search}${name && `#${name}`}`);
    } catch {
      // Safari takes 100 changes in 10 seconds. Others leave the address as it is.
    }
    if (!isWritten()) addressTimer = setTimeout(writeAddress, 1000);
  };
  const show = async (file, scroll = true) => {
    if (!file) return;
    setCurrent(file);
    clearLine();
    if (scroll) {
      inFiles() ? scrollTo(0, Math.min(scrollY, main().offsetTop)) : file.scrollIntoView();
      setCurrent(file);
    }
    await loadShown(file);
  };
  const loadShown = async (file) => {
    await load(file);
    if (!inFiles()) return;
    const around = shownFiles();
    const next = around[around.indexOf(file) + 1];
    if (next) load(next); // Ahead, so that going on is instant.
  };
  const currentFile = () => {
    putBack();
    if (main() && !inFiles() && !isWhereYouWent()) {
      const shown = (file) => {
        const { top, bottom } = file.getBoundingClientRect();
        return Math.min(bottom, innerHeight) - Math.max(top, 0);
      };
      setCurrent(files().reduce((most, file) => (shown(file) > shown(most) ? file : most)));
    }
    return current;
  };
  let scrollTimer;
  addEventListener("scroll", () => {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(currentFile, 100); // The list and the address follow.
  }, { passive: true });

  // Where you are in the diff, to go back there once it changed: at a line, or a file when none is at the top of the screen.
  const versionsShown = () => ["old", "new"].map((name) => new URLSearchParams(main().dataset.query).get(name)).join();
  const placeOnScreen = () => {
    const file = main() && currentFile();
    if (!file) return null;
    const { top } = file.getBoundingClientRect();
    const { bottom } = file.querySelector("header").getBoundingClientRect(); // It stays above the lines.
    const isUnder = (el) => el.getBoundingClientRect().bottom > bottom;
    const chunks = top < 0 && !isFolded(file) ? [...file.querySelectorAll(".body > .code .chunk")].filter(isUnder).slice(0, 2) : [];
    const row = chunks.flatMap(rowsOf).find(isUnder);
    return {
      name: addressOf(file), versions: versionsShown(), isFolded: isFolded(file), top,
      row: row && { ...placeOf(row), top: row.getBoundingClientRect().top },
      line: line && { file: line.closest(".file").dataset.file, ...placeOf(line), column: lineSide },
    };
  };
  const goBack = ({ name, versions, isFolded: wasFolded, top, row }) => {
    const file = fileNamed(name) ?? diff.querySelector(".file");
    const isSame = versions === versionsShown();
    setCurrent(file);
    const number = (el) => Number(el.querySelectorAll("i")[row.side === "LEFT" ? 0 : 1].dataset.n);
    const rows = row && isSame && !isFolded(file) ? rowsOf(file) : [];
    const its = rows.find((el) => number(el) >= row.line) ?? rows.at(-1);
    const wanted = its ? row.top : isSame && !row && isFolded(file) === wasFolded ? top : Math.max(top, 8); // From its start, when it is another diff, or that line still has to be loaded.
    if (fileNamed(name)) scrollBy(0, (its ?? file).getBoundingClientRect().top - wanted);
    else scrollTo(0, 0);
    stay();
    writeAddress();
  };
  // The same, for one that can still have to be loaded.
  const returnTo = async (place) => {
    goBack(place);
    const file = current;
    await loadShown(file);
    if (file === current && isWhereYouWent()) goBack(place);
  };
  // Changes what is around, or above, without moving what you read.
  const keepPlace = (change) => {
    const place = current && placeOnScreen();
    change();
    if (place) goBack(place);
  };
  const step = (by) => {
    const list = shownFiles();
    const at = list.indexOf(currentFile());
    show(list[at < 0 ? 0 : at + by]);
  };

  // The current line: n and p go from change to change, the arrows from line to line.
  let line = null;
  let lineSide = null; // In two columns, the one clicked.
  let selected = []; // From the line the selection started on to the current one.
  const clearLine = () => setLine(null);
  const setLine = (row, from = row, side = null) => {
    for (const el of selected) el.classList.remove("selected");
    line?.classList.remove("at");
    line = row;
    lineSide = side;
    selected = [];
    $("writer").hidden = true;
    commentHere.remove();
    if (!row) return;
    const rows = rowsOf(row.closest(".file"));
    const [first, last] = [rows.indexOf(from), rows.indexOf(row)].sort((a, b) => a - b);
    selected = first < 0 || from === row ? [row] : rows.slice(first, last + 1);
    selected.start = from;
    row.classList.add("at");
    if (!row.closest(".submodule") && !row.matches(".far")) row.append(commentHere);
    showWriter(row);
    if (selected.length > 1) for (const el of selected) el.classList.add("selected");
  };
  const commentHere = button("Comment", () => comment(), { className: "comment-here", title: "Comment on it (c)" });
  // Which line of the file a row is: the new version's, unless it only shows one that was removed, or the old one's
  // column was clicked.
  const placeOf = (row) => {
    const [before, after] = [...row.querySelectorAll("i")].map((el) => Number(el.dataset.n));
    const isOld = !after || (before && lineSide === "LEFT" && row.matches(".pair"));
    return isOld ? { side: "LEFT", line: before } : { side: "RIGHT", line: after };
  };
  let writerTimer;
  const showWriter = (row) => { // Once it stays the current one.
    clearTimeout(writerTimer);
    if (row.closest(".submodule")) return; // Its lines are another repository's.
    writerTimer = setTimeout(async () => {
      const place = placeOf(row);
      const response = await server.get(`${review}/writer?${main().dataset.query}&path=${row.closest(".file").dataset.file}&side=${place.side}&line=${place.line}`);
      const { commit, title, author, date } = await response.json();
      if (line !== row || !response.ok) return;
      const bar = $("writer");
      if (commit) {
        const by = Object.assign(document.createElement("span"), { className: "by", textContent: `${author}, ${relative(new Date(date))}` });
        const pick = Object.assign(document.createElement("button"), { type: "button", className: "link", textContent: commit.slice(0, 7), title: "Show only this commit" });
        pick.addEventListener("click", () => narrow({ commits: commit, since: null }));
        bar.replaceChildren("Written by ", pick, Object.assign(document.createElement("span"), { textContent: title }), by);
      } else {
        bar.textContent = "This line is older than the pull request.";
      }
      bar.hidden = false;
    }, 150);
  };
  diff.addEventListener("click", (event) => {
    const row = event.target.closest(".line i")?.parentElement;
    if (!row) return;
    const extend = event.shiftKey && line?.closest(".file") === row.closest(".file");
    if (row.closest(".file") !== current) setCurrent(row.closest(".file"));
    setLine(row, extend ? selected.start : row, event.target === row.firstElementChild ? "LEFT" : "RIGHT");
  });
  const rowsOf = (file) => [...file.querySelectorAll(".line")];
  const stepChange = async (by) => {
    let file = currentFile();
    if (!file) return;
    const isLeft = line && line.closest(".file") !== file && !isOnScreen(line); // You went on to another file.
    const from = isLeft ? null : line;
    file = from?.closest(".file") ?? file;
    await load(file);
    const starts = isFolded(file) ? [] : [...file.querySelectorAll(".line.first")];
    // Without a current line, from the top of the file going forward, and from its end going back.
    const isPast = (row) => !from || !!(from.compareDocumentPosition(row) & (by > 0 ? Node.DOCUMENT_POSITION_FOLLOWING : Node.DOCUMENT_POSITION_PRECEDING));
    let target = by > 0 ? starts.find(isPast) : starts.filter(isPast).at(-1);
    while (!target) {
      const list = shownFiles().filter((other) => other === file || (other.dataset.lines !== "0" && !isFolded(other)));
      file = list[list.indexOf(file) + by];
      if (!file) return;
      await load(file);
      const others = [...file.querySelectorAll(".line.first")];
      target = by > 0 ? others[0] : others.at(-1);
    }
    if (file !== current) await show(file, false);
    setLine(target);
    target.scrollIntoView({ block: "center" });
    setCurrent(file);
  };
  const isOnScreen = (el) => el.getBoundingClientRect().bottom > 0 && el.getBoundingClientRect().top < innerHeight;
  const stepLine = (by, extend) => {
    if (!line) return false;
    const rows = rowsOf(line.closest(".file"));
    const next = rows[rows.indexOf(line) + by];
    if (next) {
      setLine(next, extend ? selected.start : next, lineSide);
      next.scrollIntoView({ block: "nearest" });
      const file = next.closest(".file");
      scrollBy(0, Math.min(next.getBoundingClientRect().top - file.querySelector("header").getBoundingClientRect().bottom, 0)); // From under it.
      setCurrent(file);
    }
    return true;
  };

  // A small diff opens as a single page and a huge one file by file. The choice made here holds for this review, in
  // this tab.
  const setLayout = (layout) => {
    main().dataset.layout = layout;
    for (const file of files()) nearby.unobserve(bodyOf(file));
    if (layout === "single") {
      for (const file of files()) {
        const body = bodyOf(file);
        if ("waiting" in body.dataset) body.style.minHeight = `${Math.min(Number(body.dataset.waiting) + 2, 5000) * ROW}px`;
        nearby.observe(body);
      }
    }
  };
  const switchLayout = () => {
    if (!main()) return;
    const layout = inFiles() ? "single" : "files";
    const place = placeOnScreen();
    remember(sessionStorage, `ght-layout ${review}`, layout);
    setLayout(layout);
    returnTo(place);
    if (line && line.closest(".file") !== current) clearLine(); // It can be hidden.
  };

  const filterFiles = () => {
    const term = $("file-filter").value.trim().toLowerCase();
    for (const link of diff.querySelectorAll(".files a")) link.parentElement.hidden = !link.title.toLowerCase().includes(term);
    for (const folder of diff.querySelectorAll(".files section, .files details")) folder.hidden = !folder.querySelector("li:not([hidden])");
  };

  const fold = (file, folded) => {
    file.classList.toggle("folded", folded);
    if (folded && line?.closest(".file") === file) clearLine();
    load(file);
  };
  // As you asked: you go on from there.
  const toggleFold = (file) => {
    if (!file) return;
    fold(file, !isFolded(file));
    goOnFrom(file);
  };
  const goOnFrom = (file) => {
    if (isFolded(file) && file.getBoundingClientRect().top < 0) file.scrollIntoView(); // From its end, it can be far above.
    setCurrent(file);
  };
  diff.addEventListener("click", (event) => event.target.closest(".fold, .unfold") && toggleFold(event.target.closest(".file")));

  // Unchanged lines left out: a button shows the first ones, the last ones, or all of them.
  const STEP = 20;
  const resizeGap = (gap, start, count) => {
    gap.dataset.new = start;
    gap.dataset.count = count;
    gap.querySelector('[data-show="all"]').textContent = `⋯ ${count} unchanged line${count === 1 ? "" : "s"}`;
    return gap;
  };
  const fill = async (gap, from, wanted) => {
    if (gap.loading) return;
    gap.loading = true;
    try {
      const file = gap.closest(".file").dataset.file;
      const response = await server.get(`${review}/lines?${main().dataset.query}&path=${file}&from=${from}&count=${wanted}`);
      if (!response.ok) return;
      const rows = document.createElement("template");
      rows.innerHTML = await response.text();
      settle(rows.content);
      for (const row of rows.content.querySelectorAll(".line")) row.classList.add("far"); // From the changes: GitHub takes no comment there.
      const [start, end] = [Number(gap.dataset.new), Number(gap.dataset.new) + Number(gap.dataset.count)];
      const parts = [rows.content];
      if (from > start) parts.unshift(resizeGap(gap.cloneNode(true), start, from - start));
      if (from + wanted < end) parts.push(resizeGap(gap.cloneNode(true), from + wanted, end - from - wanted));
      const its = gap.closest(".file");
      gap.replaceWith(...parts);
      placeBoxes(its); // One can be on a line that wasn't there.
      colour(its);
    } finally {
      gap.loading = false;
    }
  };
  const showMore = (gap, which) => {
    const [start, count] = [Number(gap.dataset.new), Number(gap.dataset.count)];
    const wanted = which === "all" ? count : Math.min(STEP, count);
    return fill(gap, which === "last" ? start + count - wanted : start, wanted);
  };
  // Goes to a line of either version of a file, showing it if it was left out. Returns its row, if there is one.
  const rowAt = (file, side, number) => {
    const numbers = file.querySelectorAll(`.line > i[data-n="${number}"]`);
    return [...numbers].find((el) => (el === el.parentElement.firstElementChild) === (side === "LEFT"))?.parentElement;
  };
  const reveal = async (file, side, number) => {
    if (isFolded(file)) fold(file, false);
    await show(file, false);
    if (!rowAt(file, side, number)) {
      const gaps = [...file.querySelectorAll(".body > .code .gap")];
      if (side === "LEFT") { // Gaps have the new version's numbers: it is in the one before the next line shown.
        const next = rowsOf(file).find((row) => Number(row.firstElementChild.dataset.n) > number);
        const before = gaps.filter((el) => !next || el.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING).at(-1);
        if (before) await showMore(before, "all");
      }
      const gap = side === "RIGHT" && gaps.find((el) => Number(el.dataset.new) <= number && number < Number(el.dataset.new) + Number(el.dataset.count));
      if (gap) {
        const [start, end] = [Number(gap.dataset.new), Number(gap.dataset.new) + Number(gap.dataset.count)];
        const from = Math.max(start, number - STEP / 2);
        await fill(gap, from, Math.min(STEP, end - from));
      }
    }
    const row = rowAt(file, side, number);
    if (row) {
      setLine(row);
      row.scrollIntoView({ block: "center" });
    } else {
      file.scrollIntoView();
    }
    setCurrent(file);
    return row;
  };
  const fileNamed = (key) => files().find((file) => file.dataset.file === key);
  diff.addEventListener("click", (event) => {
    const button = event.target.closest(".more");
    if (button) showMore(button.closest(".gap"), button.dataset.show);
  });
  // Around the current change, or without one, the first on screen.
  const showAround = async () => {
    const around = line ?? [...(currentFile()?.querySelectorAll(".line.first") ?? [])].find((row) => row.getBoundingClientRect().top > 0);
    if (!around) return;
    const gaps = [...around.closest(".file").querySelectorAll(".gap")];
    const isBefore = (gap) => around.compareDocumentPosition(gap) & Node.DOCUMENT_POSITION_PRECEDING;
    const [before, after] = [gaps.filter(isBefore).at(-1), gaps.find((gap) => !isBefore(gap))];
    const top = around.getBoundingClientRect().top;
    await Promise.all([before && showMore(before, "last"), after && showMore(after, "first")]);
    scrollBy(0, around.getBoundingClientRect().top - top); // Its place on screen doesn't move.
    setCurrent(around.closest(".file"));
  };

  // Images: two versions are compared as chosen, and all of them can be seen at once.
  const comparison = (el) => el.closest(".images");
  const compare = async (images, mode) => {
    const asked = (images.asked = {}); // Only the last one shows.
    images.dataset.mode = mode;
    for (const button of images.querySelectorAll("[data-mode]")) button.setAttribute("aria-pressed", button.dataset.mode === mode);
    images.querySelector(".at").hidden = mode !== "swipe" && mode !== "overlay";
    images.querySelector("canvas")?.remove();
    images.querySelector(".differing")?.remove();
    const pair = [...images.querySelectorAll("img")];
    for (const img of pair) img.hidden = mode === "changes";
    const areRead = await Promise.all(pair.map((img) => ((img.loading = "eager"), img.decode()))).then(() => pair.length === 2, () => false);
    if (images.asked !== asked) return;
    if (!areRead) { // Its place says why, beside the other one.
      if (mode === "side") return;
      say("One of the two versions can’t be read, so there is nothing to compare.");
      return compare(images, "side");
    }
    const [width, height] = ["naturalWidth", "naturalHeight"].map((side) => Math.max(1, ...pair.map((img) => img[side])));
    const room = images.querySelector(".stage").clientWidth;
    for (const img of pair) img.style.setProperty("--width", `${Math.min(1, room / width) * img.naturalWidth}px`);
    if (mode === "changes") showChanges(images, pair, width, height);
  };
  const showChanges = (images, pair, width, height) => {
    const pixels = pair.map((img) => {
      const context = Object.assign(document.createElement("canvas"), { width, height }).getContext("2d", { willReadFrequently: true });
      context.drawImage(img, 0, 0, img.naturalWidth, img.naturalHeight);
      return context.getImageData(0, 0, width, height);
    });
    const [before, after] = pixels.map(({ data }) => new Uint32Array(data.buffer));
    const { data } = pixels[1];
    let differing = 0;
    for (let at = 0; at < after.length; at++) {
      const start = at * 4;
      if (before[at] !== after[at]) {
        differing++;
        data.set([230, 0, 122, 255], start);
      } else { // Faded, to stay out of the way.
        const grey = 255 - (255 - (data[start] + data[start + 1] + data[start + 2]) / 3) * (data[start + 3] / 255) * 0.25;
        data.set([grey, grey, grey, 255], start);
      }
    }
    const canvas = Object.assign(document.createElement("canvas"), { width, height });
    canvas.getContext("2d").putImageData(pixels[1], 0, 0);
    images.querySelector(".stage").append(canvas);
    const share = (100 * differing) / after.length;
    const text = differing ? `${share < 0.1 ? "Under 0.1" : share.toFixed(1)}% of the pixels differ` : "Every pixel is the same";
    images.querySelector(".at").after(Object.assign(document.createElement("span"), { className: "differing", textContent: text }));
  };
  diff.addEventListener("click", (event) => event.target.closest(".modes button") && compare(comparison(event.target), event.target.dataset.mode));
  diff.addEventListener("input", (event) => event.target.matches(".at") && comparison(event.target).style.setProperty("--at", `${event.target.value}%`));
  diff.addEventListener("load", ({ target }) => { // These two events don't bubble.
    const place = target.matches(".images img") && comparison(target).querySelector(`.dimensions[data-side="${target.dataset.side}"]`);
    if (place) place.textContent = `${target.naturalWidth} × ${target.naturalHeight},`;
  }, true);
  const gallery = $("gallery");
  const sayUnavailable = async ({ target }) => {
    if (!target.matches(".images img, .pair-of img") || target.failed) return;
    target.failed = true;
    const response = await server.get(target.src).catch(() => null);
    const reason = response && !response.ok ? `it is unavailable. ${await response.text()}` : "this image can’t be shown.";
    target.replaceWith(Object.assign(document.createElement("p"), { className: "unavailable", textContent: `${target.alt}: ${reason}` }));
  };
  for (const el of [diff, gallery]) el.addEventListener("error", sayUnavailable, true);
  const showImages = () => {
    if (gallery.open) return gallery.close();
    const files = shownFiles().filter((file) => "image" in file.dataset);
    if (!files.length) return;
    const list = document.createElement("ul");
    for (const file of files) {
      const [item, button, pair] = [document.createElement("li"), document.createElement("button"), document.createElement("div")];
      pair.className = "pair-of";
      for (const side of file.dataset.image.split(" ")) {
        const img = Object.assign(document.createElement("img"), { loading: "lazy", decoding: "async", alt: side === "LEFT" ? "Before" : "After" });
        img.src = `${review}/content?${main().dataset.query}&path=${file.dataset.file}&side=${side}`;
        pair.append(img);
      }
      button.append(pair, Object.assign(document.createElement("span"), { textContent: file.querySelector(".name").textContent }));
      button.type = "button";
      button.addEventListener("click", () => {
        gallery.close();
        show(file);
      });
      item.append(button);
      list.append(item);
    }
    const title = Object.assign(document.createElement("h2"), { textContent: `${files.length} image${files.length === 1 ? "" : "s"}, before and after` });
    gallery.replaceChildren(title, list);
    gallery.showModal();
  };
  gallery.addEventListener("close", () => gallery.replaceChildren());
  diff.addEventListener("click", (event) => event.target.closest("#show-images") && showImages());

  // Searches every file, on screen or not. What is picked shows in the diff.
  const search = $("search");
  const results = $("search-results");
  let searched = {}; // The diff and the text last searched for, and when the results show. An answer that comes later is dropped.
  const runSearch = () => {
    clearTimeout(searchTimer);
    const [query, text] = [main()?.dataset.query, $("search-text").value];
    if (query !== searched.query) results.replaceChildren(); // Their lines are another diff's.
    if (query !== searched.query || text !== searched.text) {
      searched = { query, text };
      searched.done = showResults(searched);
    }
    return searched.done;
  };
  const showResults = async (asked) => {
    const { query, text } = asked;
    if (!text.trim() || !query) return results.replaceChildren();
    let html = `<p class="none">${SILENT}</p>`;
    let isAnswered = false;
    try {
      const response = await server.get(`${review}/search?${query}&q=${encodeURIComponent(text)}`);
      html = await response.text();
      isAnswered = response.ok;
    } catch {
      // Said in their place.
    }
    if (asked !== searched) return;
    if (!isAnswered) searched = {}; // Searching for it again tries again.
    results.innerHTML = html;
    pick(results.querySelector("a"));
  };
  const pick = (link) => {
    if (!link) return;
    results.querySelector("[aria-current]")?.removeAttribute("aria-current");
    link.setAttribute("aria-current", "true");
    link.scrollIntoView({ block: "nearest" });
  };
  const goToResult = (link) => {
    if (!link || !main()) return;
    search.close();
    reveal(fileNamed(link.getAttribute("href").slice(1)), link.dataset.side, Number(link.dataset.line));
  };
  diff.addEventListener("click", (event) => { // Where code moved from, or to.
    const link = event.target.closest(".moved-note a");
    if (!link) return;
    event.preventDefault();
    goToResult(link);
  });
  const openSearch = () => {
    if (!main()) return;
    search.showModal();
    $("search-text").select();
    runSearch();
  };
  const goToPicked = async () => {
    const text = $("search-text").value;
    const done = runSearch(); // The results can still be those of the text before.
    const asked = searched;
    await done;
    if (search.open && asked === searched && text === $("search-text").value) goToResult(results.querySelector("[aria-current]"));
  };
  let searchTimer;
  $("search-text").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(runSearch, 150);
  });
  search.addEventListener("keydown", (event) => {
    const links = [...results.querySelectorAll("a")];
    const at = links.findIndex((link) => link.hasAttribute("aria-current"));
    if (event.key === "ArrowDown" || event.key === "ArrowUp") pick(links[at + (event.key === "ArrowDown" ? 1 : -1)]);
    else if (event.key === "Enter") goToPicked();
    else return;
    event.preventDefault();
  });
  search.addEventListener("click", (event) => {
    if (event.target === search) return search.close();
    const link = event.target.closest("a");
    if (!link) return;
    event.preventDefault();
    goToResult(link);
  });

  // How this browser likes its diffs: each choice is there or not, and goes with every request for a diff.
  const VIEWS = [["ght-review-view", "view", "split"], ["ght-review-files", "files", "tree"]];
  const switchView = (key, value) => {
    remember(localStorage, key, recall(localStorage, key) === value ? null : value);
    return loadDiff(headShown());
  };
  const switchFiles = () => switchView("ght-review-files", "tree");
  diff.addEventListener("click", (event) => event.target.closest("#switch-files") && switchFiles());

  // Whitespace changes: what to hide in each language, as in `python.blank_lines,swift`. gh-tracker knows what to hide in
  // the others.
  const HIDDEN = "ght-review-whitespace";
  const whitespaceMenu = $("whitespace-menu");
  let showsAllWhitespace = false; // Until the page closes: your choices stay.
  const switchWhitespace = async () => {
    showsAllWhitespace = !showsAllWhitespace;
    await loadDiff(headShown());
    if (main()) say(showsAllWhitespace ? "Showing every whitespace change. Press w again to hide those you chose to." : HIDING); // Else the page says why not.
  };
  const HIDING = "Hiding the whitespace changes you chose to.";
  const whitespaceChoices = () => new Map((recall(localStorage, HIDDEN) ?? "").split(",").filter(Boolean).map((choice) => [choice.split(".")[0], choice.split(".").slice(1)]));
  const placeWhitespaceMenu = () => {
    const button = fileNamed(whitespaceMenu.dataset.file)?.querySelector(".whitespace");
    if (!button || !whitespaceMenu.matches(":popover-open")) return;
    const { bottom, right } = button.getBoundingClientRect();
    whitespaceMenu.style.top = `${Math.max(8, Math.min(bottom + 6, innerHeight - whitespaceMenu.offsetHeight - 8))}px`;
    whitespaceMenu.style.left = `${Math.max(8, right - whitespaceMenu.offsetWidth)}px`;
  };
  diff.addEventListener("click", (event) => { // Before the menu opens.
    const button = event.target.closest(".whitespace");
    if (!button) return;
    const file = button.closest(".file");
    if (file !== current) setCurrent(file);
    Object.assign(whitespaceMenu.dataset, { file: file.dataset.file, language: button.dataset.language });
    $("whitespace-files").textContent = button.dataset.files;
    const hidden = whitespaceChoices().get(button.dataset.language) ?? button.dataset.hidden.split(" "); // Another tab can have changed it.
    for (const input of whitespaceMenu.querySelectorAll("input")) input.checked = hidden.includes(input.value);
  });
  whitespaceMenu.addEventListener("toggle", placeWhitespaceMenu);
  addEventListener("scroll", placeWhitespaceMenu, { passive: true });
  addEventListener("resize", placeWhitespaceMenu);
  whitespaceMenu.addEventListener("change", async () => {
    const choices = whitespaceChoices().set(whitespaceMenu.dataset.language, [...whitespaceMenu.querySelectorAll("input:checked")].map((input) => input.value));
    remember(localStorage, HIDDEN, [...choices].map((choice) => choice.flat().join(".")).join(","));
    const wereAllShown = showsAllWhitespace;
    showsAllWhitespace = false; // To see what the choice does.
    await loadDiff(headShown());
    if (wereAllShown && main()) say(HIDING);
    placeWhitespaceMenu();
  });

  // What the diff is narrowed to is in the page's address, and in every request for it.
  const query = () => new URLSearchParams(location.search);
  const narrow = (changes, head = headShown()) => {
    const wanted = query();
    for (const [name, value] of Object.entries(changes)) value === null ? wanted.delete(name) : wanted.set(name, value);
    history.replaceState(null, "", `${location.pathname}${wanted.size ? `?${wanted}` : ""}${location.hash}`);
    return loadDiff(head);
  };

  // The commits: picking some narrows the diff to them. The list stays as it was when the diff changes.
  let commitsOpen = false;
  const listCommits = (open) => {
    if (!$("commit-list")) return;
    commitsOpen = open;
    $("commit-list").hidden = !open;
    $("show-commits").setAttribute("aria-expanded", open);
    if (open) diff.querySelector("#commit-list .picked")?.scrollIntoView({ block: "nearest" });
  };
  let touching = null; // The file whose commits are the only ones listed, and their hashes.
  const filterCommits = () => {
    if (!$("commit-list")) return;
    for (const item of diff.querySelectorAll("#commit-list li")) item.hidden = !!touching && !touching.commits.includes(item.dataset.commit);
    $("touching").hidden = !touching;
    if (touching) $("touching").querySelector("code").textContent = touching.name;
  };
  const listTouching = async (file) => {
    const { base, head } = diff.querySelector(".above").dataset;
    const response = await server.get(`${review}/commits?base=${base}&old=${base}&new=${head}&path=${file.dataset.file}`);
    if (!response.ok) return;
    touching = { name: file.querySelector(".name").textContent, commits: (await response.json()).commits };
    filterCommits();
    listCommits(true);
    scrollTo(0, 0);
  };
  const stepCommit = (by) => {
    const items = [...diff.querySelectorAll("#commit-list li:not([hidden])")];
    const wanted = query().get("commits")?.split("..") ?? []; // The diff can still have to come.
    const picked = items.map((item, index) => (wanted.includes(item.dataset.commit) ? index : -1)).filter((index) => index >= 0);
    const next = items[picked.length ? (by > 0 ? picked.at(-1) : picked[0]) + by : by > 0 ? 0 : items.length - 1];
    if (next) narrow({ commits: next.dataset.commit, since: null });
  };
  const pickCommit = (item, extend) => {
    const from = query().get("commits")?.split("..")[0];
    narrow({ commits: extend && from ? `${from}..${item.dataset.commit}` : item.dataset.commit, since: null });
  };
  const showWhole = () => narrow({ commits: null, since: null });
  const showSince = () => $("since-review") && narrow({ commits: null, since: "review" });
  diff.addEventListener("click", (event) => {
    const target = (selector) => event.target.closest(selector);
    if (target("#show-commits")) listCommits(!commitsOpen);
    else if (target("#whole-diff")) showWhole();
    else if (target("#since-review")) showSince();
    else if (target("#commit-list li")) pickCommit(target("#commit-list li"), event.shiftKey);
    else if (target(".touched-by")) listTouching(target(".file"));
    else if (target("#touching button")) {
      touching = null;
      filterCommits();
    }
  });

  diff.addEventListener("input", (event) => event.target.id === "file-filter" && filterFiles());
  diff.addEventListener("keydown", (event) => {
    if (event.target.id !== "file-filter" || event.key !== "Enter") return;
    event.target.blur();
    show(shownFiles()[0]);
  });
  diff.addEventListener("click", (event) => {
    const link = event.target.closest(".files a");
    if (!link || event.metaKey || event.ctrlKey) return;
    event.preventDefault();
    show(files().find((file) => linkOf(file) === link));
  });

  let filter = null; // Its field, which stays when the diff is loaded again.
  let askedDiffs = 0;
  const loadDiff = async (head) => {
    const id = ++askedDiffs; // One that comes after a later one's is dropped.
    const wanted = query();
    if (head) wanted.set("head", head);
    for (const [key, name, value] of VIEWS) if (recall(localStorage, key) === value) wanted.set(name, value);
    if (recall(localStorage, HIDDEN)) wanted.set("hide", recall(localStorage, HIDDEN));
    if (showsAllWhitespace) wanted.set("whitespace", "all");
    const started = Date.now();
    const elapsed = setInterval(() => {
      if (Date.now() - started > 3000 && $("elapsed")) $("elapsed").textContent = ` ${Math.round((Date.now() - started) / 1000)} s`;
    }, 1000);
    let html = null;
    try {
      html = await (await server.get(`${review}/diff?${wanted}`)).text(); // A problem comes as HTML too.
    } catch {
      // Said in its place.
    } finally {
      clearInterval(elapsed);
    }
    if (id !== askedDiffs) return;
    const place = placeOnScreen();
    const area = diff.contains(document.activeElement) && document.activeElement; // You may be typing in it.
    const [from, to] = [area?.selectionStart, area?.selectionEnd];
    diff.innerHTML = html ?? `<p class="loading">${SILENT}</p>`;
    clearLine();
    current = null;
    if (html === null) return;
    if (filter) $("file-filter")?.replaceWith(filter);
    filter = $("file-filter") ?? filter;
    const { base, head: latest } = diff.querySelector(".above")?.dataset ?? {};
    if (draftsAt !== `${base} ${latest}`) {
      loadDrafts();
      loadViewed();
      loadFindings();
      loadBecame();
    }
    updateTimes();
    filterCommits();
    listCommits(commitsOpen);
    if (search.open) runSearch();
    if (!main()) return;
    settle(diff);
    placeBoxes();
    filterFiles();
    placeViewed();
    if (area?.isConnected) {
      area.focus({ preventScroll: true });
      if (from != null) area.setSelectionRange(from, to); // It can be a button.
    }
    setLayout(recall(sessionStorage, `ght-layout ${review}`) ?? main().dataset.layout);
    if (place) await returnToDiff(place);
    else { // The file in the address, or the first one, at the top of the page.
      const named = fileNamed(location.hash.slice(1));
      show(named ?? files()[0], !!named);
    }
    goToWanted();
  };
  // When it is the same one, shown otherwise, the current line and a file you unfolded stay so too.
  const returnToDiff = async (place) => {
    const isSame = place.versions === versionsShown();
    const file = fileNamed(place.name) ?? files()[0];
    if (isSame && isFolded(file) !== place.isFolded) fold(file, place.isFolded);
    const loading = returnTo(place);
    const at = isSame && place.line;
    if (!at) return;
    if (inFiles()) await loading;
    const row = !line && fileNamed(at.file) && rowAt(fileNamed(at.file), at.side, at.line);
    if (row && !isFolded(row.closest(".file")) && (!inFiles() || row.closest(".file") === current)) setLine(row, row, at.column);
  };

  const loadDetails = async () => {
    try {
      const parts = await server.read(`${review}/details`);
      $("header").innerHTML = parts.header;
      linkBack();
      const openChecks = [...$("details").querySelectorAll(".check-log[open]")]; // With the logs they show.
      $("details").innerHTML = parts.details;
      areThreadsRead = true;
      for (const check of openChecks) $("details").querySelector(`.check-log[data-job="${check.dataset.job}"]`)?.replaceWith(check);
      takeThreads();
      countDrafts();
    } catch (error) {
      const reason = document.createElement("p");
      reason.className = "problem reason";
      reason.textContent = error.message;
      $("details").replaceChildren(reason);
    }
    updateTimes();
  };

  const post = (part, ...more) => server.post(`${review}/${part}`, ...more);

  // What you write is saved as you type, by gh-tracker only: one request at a time, so that the last text stays.
  // `send` answers with why it wasn't saved, if so, and whether trying again can help.
  const unsaved = new Set();
  let edits = 0; // Of anything, since the page opened.
  const saver = (send, status) => {
    let text, timer;
    let running = null;
    const run = async () => {
      while (unsaved.has(saving)) {
        const sent = text;
        const { problem = null, again = false } = await send(sent);
        saving.problem = problem;
        status.classList.toggle("failed", problem !== null);
        if (problem) {
          status.textContent = `Not saved. ${problem}`;
          if (!sent.trim() && !again) unsaved.delete(saving);
          if (again) timer = setTimeout(saving.now, 5000);
          return;
        }
        if (text !== sent) continue;
        unsaved.delete(saving);
        status.textContent = sent.trim() ? "Saved, only you see it" : "";
      }
    };
    const saving = {
      problem: null, // Why the last text isn't saved, if it isn't.
      change: (value) => {
        edits++;
        text = value;
        unsaved.add(saving);
        clearTimeout(timer);
        timer = setTimeout(saving.now, 300);
      },
      now: () => {
        clearTimeout(timer);
        return (running ??= run().finally(() => (running = null)));
      },
      leave: () => send(text, true),
    };
    return saving;
  };
  // Every save says what it replaces: gh-tracker refuses it when another tab changed that. `save` answers as `post` does.
  const knowingSaver = (save, status) => {
    let known = [""]; // What gh-tracker can have, unless another tab changed it: the last text read or saved, and those sent since.
    const saving = saver(async (body, isLeaving) => {
      const was = known;
      known = [...new Set([was[0], ...was.slice(-2), body])];
      try {
        const answer = await save({ body, was }, isLeaving);
        known = answer.ok ? [body] : was;
        return answer.ok ? {} : { problem: answer.error };
      } catch {
        return { problem: SILENT, again: true };
      }
    }, status);
    // Deletes what is saved. Returns whether nothing is anymore.
    const drop = async () => {
      saving.change("");
      await saving.now();
      const isGone = !saving.problem || !known.some((text) => text.trim());
      if (!isGone) status.textContent = `Not deleted. ${saving.problem}`;
      saving.problem = null; // Its text is shown again, as gh-tracker has it.
      unsaved.delete(saving);
      return isGone;
    };
    const startFrom = (text) => {
      known = [text];
      if (!saving.problem) return;
      saving.problem = null;
      status.textContent = "";
      status.classList.remove("failed");
    };
    const wasSent = () => {
      edits++; // What is being read again can still have it.
      startFrom("");
    };
    return Object.assign(saving, { startFrom, wasSent, was: () => known, drop, status });
  };
  const textSaver = (about, status) => knowingSaver((text, isLeaving) => post("text", { about, ...text }, isLeaving), status);
  addEventListener("pagehide", () => { for (const saving of unsaved) saving.leave(); });
  addEventListener("beforeunload", (event) => [...unsaved].some((saving) => saving.problem) && event.preventDefault());

  // Your comments, by id. Each has one box, on its line, or at the top of its file when the diff doesn't show that line.
  // Those on lines that new commits changed are lost: they wait for you to place them again.
  const drafts = new Map();
  const written = () => [...drafts.values()].filter((draft) => draft.body.trim());
  const whereText = ({ start, end }) => {
    if (!end) return "On the whole file";
    const name = ({ side, line }) => `line ${line}${side === "LEFT" ? " of the old version" : ""}`;
    const text = start.side !== end.side ? `${name(start)} to ${name(end)}` : start.line === end.line ? name(end) : `lines ${start.line} to ${name(end).slice(5)}`;
    return `On ${text}`;
  };
  // A finding or a lost comment becomes something else once, however many times you click. Its box stays until that is saved.
  const becoming = new Set(); // Their ids.
  const once = async ({ id }, act) => {
    if (becoming.has(id)) return;
    becoming.add(id);
    try {
      await act();
    } finally {
      becoming.delete(id);
    }
  };
  const addDraft = (draft) => {
    const status = make("span", { className: "saved" });
    const [where, area] = [make("span"), make("textarea", { value: draft.body, placeholder: "Comment, in Markdown" })];
    const suggest = button("Suggest a change", () => suggestChange(draft, area), { title: "Adds the code, for you to change" });
    const code = make("pre");
    const forLost = [
      button("Place it again", () => {
        $("drafts").close();
        pickPlace(draft);
      }),
      button("Move it to the summary", () => moveToSummary(draft)),
    ];
    draft.describe = () => {
      where.textContent = !draft.isLost ? whereText(draft) : draft.end ? "The code it was on changed" : "The pull request doesn’t change this file anymore";
      area.ariaLabel = `Comment on ${draft.name}. ${where.textContent}`;
      code.textContent = draft.code.join("\n");
      code.hidden = !draft.code.length;
      suggest.hidden = draft.isLost || !draft.code.length || draft.start.side === "LEFT" || draft.end.side === "LEFT";
      for (const action of forLost) action.hidden = !draft.isLost;
    };
    draft.saving = knowingSaver(async (text, isLeaving) => {
      const { id, file, start, end, base, commit } = draft;
      const { ok, error, ...place } = await post("draft", { id, file, lines: end && { start, end }, ...text, base, commit }, isLeaving);
      const isNew = !text.was.some((body) => body.trim()); // GitHub's lines only matter then.
      if (!ok) return { ok, error: isNew && fileNamed(file)?.querySelector(".hides") ? `${error} Whitespace changes are hidden here: press w to see the lines as GitHub has them.` : error };
      Object.assign(draft, place);
      draft.describe();
      return { ok };
    }, status);
    const remove = button("Delete", () => (!area.value.trim() || confirm("Delete this comment?")) && dropDraft(draft));
    draft.box = make("section", { className: draft.isLost ? "draft lost" : "draft" }, make("p", { className: "where" }, where, status), code, area, make("p", {}, suggest, ...forLost, remove));
    area.addEventListener("input", () => {
      draft.body = area.value;
      draft.saving.change(area.value);
      countDrafts();
    });
    area.addEventListener("keydown", (event) => event.key === "Escape" && !area.value.trim() && dropDraft(draft));
    draft.describe();
    drafts.set(draft.id, draft);
    return area;
  };
  // It stays, and says why, when it can't be deleted.
  const dropDraft = async (draft) => {
    const area = draft.box.querySelector("textarea");
    area.readOnly = true;
    const isGone = await draft.saving.drop();
    area.readOnly = false;
    if (isGone) removeDraft(draft);
  };
  const removeDraft = (draft) => {
    (draft.box.closest("li") ?? draft.box).remove();
    drafts.delete(draft.id);
    countDrafts();
    closeIfNoDraft();
  };
  const closeIfNoDraft = () => written().length || unsendable().length || $("drafts").close();
  let placing = null; // The lost comment, or finding, that goes on the next line picked.
  const pickPlace = (lost) => {
    place(lost);
    if (fileNamed(lost.file)) show(fileNamed(lost.file));
    say("Go to the line it is about now, or select a range, then press c or “Place it here”. Esc cancels.");
  };
  const place = (draft) => {
    placing = draft;
    commentHere.textContent = draft ? "Place it here" : "Comment";
  };
  const fenceFor = (code) => "`".repeat(Math.max(3, ...[...code.matchAll(/`+/g)].map(([run]) => run.length + 1)));
  const moveToSummary = (draft) => once(draft, async () => (await addToSummary(`\`${draft.name}\``, draft.code.join("\n"), draft.body)) && dropDraft(draft));
  const addToSummary = async (about, code, body) => {
    if (!areDraftsRead) return say("What you wrote before isn’t read yet."), false;
    const fence = fenceFor(code);
    const quoted = code && `${fence}\n${code}\n${fence}\n`;
    const { summary } = finishForm.elements;
    summary.value = `${summary.value.trim()}\n\n${about}:\n${quoted}${body}`.trim();
    summarySaving.change(summary.value);
    await summarySaving.now();
    if (summarySaving.problem) say(summarySaving.problem);
    return !summarySaving.problem;
  };
  const isPlaced = ({ end, commit }) => {
    const shown = new URLSearchParams(main()?.dataset.query);
    return !!end && shown.get("new") === commit && (end.side === "RIGHT" || shown.get("old") === shown.get("base"));
  };
  // Your comments, the threads and what agents found go on their lines, in one file or in all of them.
  const BOXES = ".draft, .thread, .finding";
  const placeBoxes = (only) => {
    const boxes = [...threads.values(), ...[...findings.values()].filter((finding) => !finding.isLost)];
    if (!$("drafts").open) boxes.push(...drafts.values()); // It has them, until it closes.
    for (const { file: name, end, commit, box } of boxes) {
      const file = fileNamed(name);
      if ((only && file !== only) || box.contains(document.activeElement)) continue;
      box.remove();
      if (!file || "waiting" in bodyOf(file).dataset) continue;
      const row = isPlaced({ end, commit }) && rowAt(file, end.side, end.line);
      if (row) {
        let last = row;
        while (last.nextElementSibling?.matches(BOXES)) last = last.nextElementSibling;
        last.after(box);
      } else {
        const others = [...bodyOf(file).children].filter((child) => child.matches(BOXES));
        others.length ? others.at(-1).after(box) : bodyOf(file).prepend(box);
      }
    }
    listLeftThreads();
    listLostFindings();
  };
  const countDrafts = () => {
    const count = written().length;
    const lost = written().filter((draft) => draft.isLost).length;
    if ($("show-drafts")) {
      const all = count + unsendable().length;
      $("show-drafts").hidden = !all;
      $("show-drafts").textContent = plural(all, "unsent comment") + (lost ? `, ${lost} to place again` : "");
    }
    const withIt = finishForm.querySelector(".with-it");
    withIt.hidden = !count;
    const text = lost ? `${lost} of your ${plural(count, "comment")} ${lost === 1 ? "is" : "are"} on code that changed: place again, move here or delete first. ` : `${plural(count, "comment")} will be sent with it. `;
    withIt.replaceChildren(text, button("Read over", () => {
      finishing.close();
      listDrafts();
    }));
  };
  let draftsAt = null; // The version of the pull request they are placed on.
  let areDraftsRead = false; // Until then, you can't write where something can be saved already.
  let askedDrafts = 0;
  const loadDrafts = async () => {
    const id = ++askedDrafts; // An answer that comes after a later one's is dropped.
    const { base, head } = diff.querySelector(".above")?.dataset ?? {};
    draftsAt = head && `${base} ${head}`;
    let answer, before;
    do {
      await Promise.all([...unsaved].map((saving) => saving.now()));
      before = edits;
      answer = await (await server.get(`${review}/drafts${head ? `?base=${base}&old=${base}&new=${head}` : ""}`)).json();
      if (id !== askedDrafts) return;
    } while (edits !== before); // You wrote meanwhile: it can lack that.
    if (answer.error) return say(answer.error);
    const { texts, comments } = answer;
    const area = document.activeElement;
    const [from, to] = [area?.selectionStart, area?.selectionEnd];
    const writing = [...drafts.values()].find(({ box }) => box.contains(area));
    for (const draft of drafts.values()) {
      const isNew = !draft.body.trim() && draft.commit === head && !comments.some(({ id }) => id === draft.id);
      if (isNew || unsaved.has(draft.saving)) continue; // Only this page has it.
      draft.box.remove();
      drafts.delete(draft.id);
    }
    for (const comment of comments) {
      if (drafts.has(comment.id)) continue;
      addDraft(comment);
      comment.saving.startFrom(comment.body);
    }
    for (const [area, saving, text = ""] of [[finishForm.elements.summary, summarySaving, texts.summary], [general.querySelector("textarea"), generalSaving, texts.comment]]) {
      if (unsaved.has(saving)) continue;
      area.value = text;
      saving.startFrom(text);
    }
    replies = Object.fromEntries(Object.entries(texts).filter(([about]) => about !== "summary" && about !== "comment"));
    if (!areDraftsRead) {
      const forms = [finishForm, general, ...[...threads.values()].map(({ box }) => box)]; // Threads wait for the diff to be in the page.
      for (const form of forms) for (const area of form.querySelectorAll("textarea")) area.readOnly = false;
      areDraftsRead = true;
    }
    for (const thread of threads.values()) resumeReply(thread);
    if (placing && !findings.has(placing.id)) place(null);
    placeBoxes();
    if ($("drafts").open && closeIfNoDraft()) listDrafts(); // Its boxes were replaced.
    if (writing && area !== document.activeElement) {
      const again = drafts.get(writing.id)?.box.querySelector("textarea");
      again?.focus({ preventScroll: true });
      again?.setSelectionRange(from, to);
    }
    countDrafts();
    const lost = comments.filter((comment) => comment.isLost).length;
    if (lost) say(`${plural(lost, "unsent comment")} on code that changed since.`, button("See them", listDrafts));
  };
  // On the current line or range, or on the whole of `onFile`, as for a submodule: its lines are another repository's.
  const comment = async (onFile) => {
    if (!main()) return;
    $("said").hidden = true;
    if (new URLSearchParams(main().dataset.query).get("new") !== headShown() || !news.hidden) {
      return say("Comments go on the latest commit, and this diff doesn’t end there.", button("Show the latest commit", showLatest));
    }
    if (!onFile && !line) return say("Comments go on the current line. Click a line’s number first, or press n.");
    const file = onFile ?? line.closest(".file");
    if (file !== current) setCurrent(file);
    if (isFolded(file)) fold(file, false);
    await load(file);
    const [start, end] = onFile || line.closest(".submodule") ? [null, null] : [placeOf(selected.start), placeOf(line)];
    const shown = new URLSearchParams(main().dataset.query);
    if ([start, end].some((place) => place?.side === "LEFT") && shown.get("old") !== shown.get("base")) {
      return say("Comments on removed lines go on the whole diff, and this is a part of it.", button("Show the whole diff", showWhole));
    }
    const at = JSON.stringify([start, end]);
    const there = [...drafts.values()].find((draft) => !draft.isLost && draft.file === file.dataset.file && JSON.stringify([draft.start, draft.end]) === at);
    if (there && !placing) return there.box.querySelector("textarea").focus();
    const where = { file: file.dataset.file, name: file.querySelector(".name").textContent, start, end };
    const replaced = placing;
    if (!replaced) return writeComment(where, "");
    await once(replaced, async () => {
      if (!(await writeComment(where, replaced.body))) return;
      place(null);
      await (findings.has(replaced.id) ? handled(replaced) : dropDraft(replaced));
    });
  };
  const versionShown = () => {
    const { base, head: commit } = diff.querySelector(".above").dataset;
    return { base, commit };
  };
  // Opens a comment there. One that comes with a text is dropped when it can't be saved. Returns whether it was saved.
  const writeComment = async ({ file, name, start, end }, body) => {
    const draft = { id: crypto.randomUUID().replaceAll("-", ""), file, name, start, end, body, ...versionShown(), code: [], isLost: false };
    const area = addDraft(draft);
    draft.saving.change(body); // Says whether GitHub takes a comment there, and gives the code to suggest.
    const saved = draft.saving.now();
    placeBoxes(fileNamed(file));
    area.focus({ preventScroll: true });
    draft.box.scrollIntoView({ block: "nearest" });
    if (fileNamed(file)) setCurrent(fileNamed(file));
    countDrafts();
    await saved;
    const { problem } = draft.saving;
    if (problem && body) {
      draft.saving.drop();
      removeDraft(draft);
      say(problem);
    }
    return !problem;
  };
  const showLatest = () => {
    $("said").hidden = true;
    const head = news.hidden ? headShown() : news.dataset.head;
    news.hidden = true;
    return narrow({ commits: null }, head);
  };
  const suggestChange = (draft, area) => {
    const code = draft.code.join("\n").replaceAll("\r", "");
    const fence = fenceFor(code);
    const [from, to] = [area.selectionStart, area.selectionEnd];
    const opening = `${from && area.value[from - 1] !== "\n" ? "\n" : ""}${fence}suggestion\n`;
    area.setRangeText(`${opening}${code}\n${fence}\n`, from, to);
    area.focus();
    area.setSelectionRange(from + opening.length, from + opening.length + code.length);
    area.dispatchEvent(new Event("input"));
  };
  // Lists them all, each in its own box, which goes back to its line when the list closes.
  const listDrafts = () => {
    const dialog = $("drafts");
    const order = files().map((file) => file.dataset.file);
    const all = written().sort((a, b) => b.isLost - a.isLost || order.indexOf(a.file) - order.indexOf(b.file) || (a.end?.line ?? 0) - (b.end?.line ?? 0));
    const kept = unsendable().map(listedReply);
    if (!all.length && !kept.length) return say("You have no unsent comment.");
    const items = all.map((draft) => {
      const file = fileNamed(draft.file);
      const goTo = () => {
        dialog.close();
        isPlaced(draft) ? reveal(file, draft.end.side, draft.end.line) : show(file);
      };
      const name = make("p", { className: "name" }, file ? button(draft.name, goTo, { title: "Go to it" }) : draft.name);
      return make("li", {}, name, draft.box);
    });
    dialog.replaceChildren(make("h2", { textContent: plural(all.length + kept.length, "unsent comment") }), make("ol", {}, ...items, ...kept));
    dialog.showModal();
  };
  // One that can only be read and deleted.
  const listedReply = ([id, text]) => {
    const saving = replySaving(id);
    if (!unsaved.has(saving)) saving.startFrom(text);
    const why = threads.has(id) ? "The thread you answered takes no more replies" : "The thread you answered is gone";
    const remove = button("Delete", async () => {
      if (!confirm("Delete this reply?") || !(await saving.drop())) return;
      delete replies[id];
      item.remove();
      countDrafts();
      closeIfNoDraft();
    });
    const box = make("section", { className: "draft lost" }, make("p", { className: "where" }, why, saving.status), make("textarea", { value: text, readOnly: true, ariaLabel: `Your reply. ${why}` }), make("p", {}, remove));
    const item = make("li", {}, box);
    return item;
  };
  $("drafts").addEventListener("close", () => {
    placeBoxes();
    $("drafts").replaceChildren();
  });
  $("drafts").addEventListener("click", (event) => event.target === $("drafts") && $("drafts").close());
  document.addEventListener("click", (event) => event.target.closest("#show-drafts") && listDrafts());
  diff.addEventListener("click", (event) => {
    const asked = event.target.closest(".comment-on");
    if (asked) comment(asked.closest(".file"));
  });

  // Threads: what others said. They come with the description, and go on their lines, or at the top of their file.
  const threads = new Map(); // By id.
  let areThreadsRead = false; // Those that come with the page can be old.
  let replies = {}; // What you started writing, by thread.
  // Those you can't send, as their thread is gone or takes no more replies.
  const unsendable = () => (areThreadsRead ? Object.entries(replies).filter(([id, text]) => text.trim() && !threads.get(id)?.box.querySelector("form")) : []);
  const isUnsendable = (thread) => unsendable().some(([id]) => id === thread);
  const repliesSaving = new Map(); // By thread, which they outlive.
  const replySaving = (id) => {
    if (!repliesSaving.has(id)) repliesSaving.set(id, textSaver(id, make("p", { className: "saved", role: "status" })));
    return repliesSaving.get(id);
  };
  let wanted = /^#(discussion_r|issuecomment-|pullrequestreview-)\d+$/.test(location.hash) ? location.hash.slice(1) : null; // The comment to open at, from the list.
  const isResolved = (box) => box.querySelector(".resolve")?.dataset.resolved === "false";
  const takeThreads = () => {
    const came = $("threads");
    const area = document.activeElement?.closest(".thread form") && document.activeElement; // You may be typing in one.
    const [from, to] = [area?.selectionStart, area?.selectionEnd];
    const answered = area && threadOf(area).id;
    const before = new Map(threads);
    threads.clear();
    for (const box of [...(came?.children ?? [])]) {
      const { thread: id, file, side, line: number } = box.dataset;
      const html = box.outerHTML;
      const known = before.get(id);
      before.delete(id);
      const thread = known?.html === html ? known : { id, file, end: side ? { side, line: Number(number) } : null, box, html };
      if (known && known !== thread) known.box.remove();
      thread.commit = came.dataset.head;
      threads.set(id, thread);
      if (thread !== known) {
        const oldForm = known?.box.querySelector("form");
        if (known && (id === answered || isResolved(known.box) === isResolved(box))) box.open = known.box.open;
        if (oldForm) box.querySelector("form")?.replaceWith(oldForm); // Without one, it takes no more replies.
        resumeReply(thread);
      }
    }
    for (const { box } of before.values()) box.remove();
    came?.replaceChildren();
    placeBoxes();
    if (area?.isConnected && area !== document.activeElement) {
      area.focus({ preventScroll: true });
      area.setSelectionRange?.(from, to);
    } else if (area && !area.readOnly && isUnsendable(answered)) listDrafts(); // As when it can't be sent.
    goToWanted();
    loadBecame();
  };
  // What the lines of outdated ones became, up to the latest commit shown: read from the code, so it comes after both.
  const loadBecame = async () => {
    const { base, head } = diff.querySelector(".above")?.dataset ?? {};
    const outdated = [...threads.values()].filter((thread) => thread.box.querySelector(".became") && thread.becameAt !== head);
    if (!head || !outdated.length) return;
    for (const thread of outdated) thread.becameAt = head;
    try {
      const answer = await server.read(`${review}/became?base=${base}&old=${base}&new=${head}`);
      for (const thread of outdated) if (thread.becameAt === head && answer[thread.id]) thread.box.querySelector(".became").innerHTML = answer[thread.id];
    } catch {
      for (const thread of outdated) thread.becameAt = null; // The next time the diff or the threads are read. The old code stays.
    }
  };
  // A list above the files, open or closed as you left it. What your cursor is in isn't moved, as that would take it out.
  const listAbove = (className, open) => {
    const title = make("summary");
    const list = make("details", { className: `${className} apart`, open }, title);
    const show = (text, items) => {
      title.textContent = text;
      const all = [title, ...items];
      const at = all.findIndex((item) => item.parentElement === list && item.contains(document.activeElement));
      if (at < 0) list.replaceChildren(...all);
      else {
        for (const old of [...list.children]) if (old !== all[at]) old.remove();
        all[at].before(...all.slice(0, at));
        all[at].after(...all.slice(at + 1));
      }
      const above = diff.querySelector(".above");
      if (list.parentElement !== above) above.append(list);
    };
    return { show, hide: () => list.remove() };
  };
  // Those on files that the whole diff doesn't have anymore.
  const leftThreads = listAbove("left-threads", false);
  const listLeftThreads = () => {
    const shown = new URLSearchParams(main()?.dataset.query);
    if (!main() || shown.get("new") !== headShown() || shown.get("old") !== shown.get("base")) return leftThreads.hide();
    const left = [...threads.values()].filter((thread) => !fileNamed(thread.file));
    if (!left.length) return leftThreads.hide();
    const items = left.flatMap((thread) => [make("p", { className: "name", textContent: decodeURIComponent(thread.file) }), thread.box]);
    leftThreads.show(`${plural(left.length, "thread")} on files it doesn’t change anymore`, items);
  };
  let threadSeen = null; // The last one gone to.
  const goToThread = async (id) => {
    const thread = [...threads.values()].find(({ box }) => box.querySelector(`#${CSS.escape(id)}`));
    if (!thread || !main()) return;
    wanted = null;
    threadSeen = thread.id;
    const file = fileNamed(thread.file);
    if (file) {
      if (isFolded(file)) fold(file, false);
      await show(file, false);
      if (isPlaced(thread) && !rowAt(file, thread.end.side, thread.end.line)) await reveal(file, thread.end.side, thread.end.line);
    } else if (thread.box.closest(".left-threads")) thread.box.closest(".left-threads").open = true;
    thread.box.open = true;
    const comment = thread.box.querySelector(`#${CSS.escape(id)}`);
    comment.scrollIntoView({ block: "center" });
    if (file) setCurrent(file);
    pointOut(thread.box);
  };
  const pointOut = (box) => {
    box.classList.add("found");
    setTimeout(() => box.classList.remove("found"), 2000);
  };
  // Nothing happens before what it is in was read.
  const goToWanted = () => {
    if (!wanted) return;
    if (wanted.startsWith("discussion")) return goToThread(wanted);
    const remark = $("details").querySelector(`#${CSS.escape(wanted)}`);
    if (!remark || !main()) return;
    wanted = null;
    document.body.classList.remove("without-details");
    remark.scrollIntoView({ block: "nearest" });
    pointOut(remark);
  };
  // The next unresolved one, after the last gone to.
  const nextThread = () => {
    const order = files().map((file) => file.dataset.file);
    const open = [...threads.values()].filter(({ box }) => !isResolved(box));
    open.sort((a, b) => order.indexOf(a.file) - order.indexOf(b.file) || (a.end?.line ?? 0) - (b.end?.line ?? 0));
    const next = open[(open.findIndex(({ id }) => id === threadSeen) + 1) % open.length];
    if (next) goToThread(next.box.querySelector("li").id);
  };
  const threadOf = (el) => threads.get(el.closest(".thread").dataset.thread);
  const openReply = (thread) => {
    const form = thread.box.querySelector("form");
    if (!form) return;
    const area = form.querySelector("textarea");
    form.querySelector(".saved").replaceWith(replySaving(thread.id).status);
    if (!areDraftsRead) area.readOnly = true;
    thread.box.open = true;
    form.hidden = false;
    return area;
  };
  const resumeReply = (thread) => {
    const text = replies[thread.id];
    const form = thread.box.querySelector("form");
    if (!text || !form || (!form.hidden && form.querySelector("textarea").value)) return;
    openReply(thread).value = text;
    replySaving(thread.id).startFrom(text);
  };
  // To the thread on the current line, or else on screen: the one last gone to, or the first.
  const replyHere = () => {
    const isInSight = ({ box }) => box.isConnected && box.getBoundingClientRect().bottom > 60 && box.getBoundingClientRect().top < innerHeight; // Not under a header.
    const byPlace = [...threads.values()].filter((thread) => isInSight(thread) && thread.box.querySelector("form")).sort((a, b) => a.box.getBoundingClientRect().top - b.box.getBoundingClientRect().top);
    const isAfterLine = ({ box }) => {
      let row = box.previousElementSibling;
      while (row?.matches(BOXES)) row = row.previousElementSibling;
      return row && row === line;
    };
    const thread = byPlace.find(isAfterLine) ?? byPlace.find(({ id }) => id === threadSeen) ?? byPlace[0];
    if (!thread) return say("No thread on screen to reply to.");
    openReply(thread).focus();
  };
  // Changes one on GitHub, which then says how it is: also when it refused, or its answer was lost.
  const change = async (thread, button, part, body) => {
    button.disabled = true;
    thread.box.querySelector(".refusal").hidden = true;
    let problem = null;
    try {
      problem = (await post(part, { thread: thread.id, ...body })).error ?? null;
      await loadDetails();
    } catch {
      problem = SILENT;
    }
    button.disabled = false;
    const refusal = (threads.get(thread.id) ?? thread).box.querySelector(".refusal");
    refusal.textContent = problem ?? "";
    refusal.hidden = !problem;
    return !problem;
  };
  const sendReply = async (thread) => {
    const [form, saving] = [thread.box.querySelector("form"), replySaving(thread.id)];
    const [area, submit] = [form.querySelector("textarea"), form.querySelector("[type=submit]")];
    if (submit.disabled || area.readOnly) return;
    submit.disabled = area.readOnly = true;
    await saving.now();
    const isSent = !saving.problem && (await change(thread, submit, "reply", { comment: Number(thread.box.dataset.first), body: area.value, was: saving.was() }));
    submit.disabled = area.readOnly = false;
    if (!isSent) return isUnsendable(thread.id) && listDrafts(); // What you go on typing would be keys of the page.
    area.value = "";
    saving.wasSent();
    form.hidden = true;
    delete replies[thread.id];
    countDrafts();
  };
  document.addEventListener("click", (event) => {
    const at = event.target.closest(".thread button, #next-thread");
    if (!at) return;
    if (at.id === "next-thread") return nextThread();
    const thread = threadOf(at);
    if (at.matches(".reply")) openReply(thread).focus();
    else if (at.matches(".resolve")) change(thread, at, "resolve", { resolved: at.dataset.resolved === "true" });
    else if (at.matches(".cancel")) dropReply(thread);
  });
  // It stays, and says why, when it can't be deleted.
  const dropReply = async (thread) => {
    const form = thread.box.querySelector("form");
    const area = form.querySelector("textarea");
    if (area.readOnly || (area.value.trim() && !confirm("Delete this reply?"))) return;
    area.readOnly = true;
    const isGone = await replySaving(thread.id).drop();
    area.readOnly = false;
    if (!isGone) return;
    area.value = "";
    form.hidden = true;
    delete replies[thread.id];
  };
  document.addEventListener("input", ({ target }) => {
    if (!target.matches(".thread textarea")) return;
    const { id } = threadOf(target);
    replies[id] = target.value;
    replySaving(id).change(target.value);
  });
  document.addEventListener("submit", (event) => {
    if (!event.target.matches(".thread form")) return;
    event.preventDefault();
    sendReply(threadOf(event.target));
  });
  document.addEventListener("keydown", (event) => {
    if (!event.target.matches(".thread textarea") || !sendingKey(event)) return;
    event.preventDefault();
    sendReply(threadOf(event.target));
  });

  $("details").addEventListener("click", async (event) => {
    const rerun = event.target.closest(".rerun");
    if (!rerun) return;
    rerun.disabled = true;
    const answer = await post("rerun", {}).catch(() => ({ error: SILENT }));
    rerun.disabled = false;
    if ("ok" in answer) await loadDetails(); // Also when it wasn't done: GitHub can have more to say.
    const problem = answer.error ?? answer.problem;
    const refusal = $("details").querySelector(".rerunning + .refusal");
    if (problem && !refusal) say(problem);
    if (!refusal) return;
    refusal.textContent = problem ?? "";
    refusal.hidden = !problem;
  });

  // The conversation is beside the diff, with a form that stays when it is read again.
  const general = $("general");
  const generalSaving = textSaver("comment", general.querySelector(".saved"));
  const sendGeneral = async () => {
    const [area, submit, refusal] = [general.querySelector("textarea"), general.querySelector("[type=submit]"), general.querySelector(".refusal")];
    if (submit.disabled || area.readOnly) return;
    submit.disabled = area.readOnly = true;
    refusal.hidden = true;
    await generalSaving.now();
    let problem = generalSaving.problem;
    if (!problem) {
      try {
        const answer = await post("comment", { body: area.value, was: generalSaving.was() });
        if (answer.ok) {
          area.value = general.querySelector(".saved").textContent = "";
          generalSaving.wasSent();
        } else problem = answer.error;
      } catch {
        problem = SILENT;
      }
    }
    submit.disabled = area.readOnly = false;
    refusal.textContent = problem ?? "";
    refusal.hidden = !problem;
    if (problem !== SILENT) await loadDetails();
  };
  general.addEventListener("input", (event) => generalSaving.change(event.target.value));
  general.addEventListener("submit", (event) => {
    event.preventDefault();
    sendGeneral();
  });
  general.addEventListener("keydown", (event) => {
    if (!sendingKey(event)) return;
    event.preventDefault();
    sendGeneral();
  });
  const hideBots = (hidden) => document.body.classList.toggle("without-bots", hidden);
  hideBots(recall(localStorage, "ght-review-bots") === "hidden");
  document.addEventListener("click", (event) => {
    if (event.target.closest("#toggle-bots")) remember(localStorage, "ght-review-bots", hideBots(!document.body.classList.contains("without-bots")) ? "hidden" : null);
  });

  // What agents found: only you see it, until you keep one, which makes it a comment of yours.
  const findings = new Map(); // By id.
  const handledHere = new Set(); // Their ids: an answer asked for before can still have them.
  let findingsAt = ""; // What was last read, for the version of the pull request it was placed on.
  const loadFindings = async () => {
    const { base, head } = diff.querySelector(".above")?.dataset ?? {};
    if (!head) return;
    const [version, seen] = findingsAt.split("|");
    const answer = await (await server.get(`${review}/findings?base=${base}&old=${base}&new=${head}&seen=${version === `${base} ${head}` ? encodeURIComponent(seen) : ""}`)).json();
    if (!answer.findings || head !== headShown()) return;
    findingsAt = `${base} ${head}|${answer.stamp}`;
    for (const { box } of findings.values()) box.remove();
    findings.clear();
    for (const finding of answer.findings) if (!handledHere.has(finding.id)) findings.set(finding.id, Object.assign(finding, { box: findingBox(finding, head) }));
    problems = answer.problems;
    placeBoxes();
  };
  let problems = [];
  const findingBox = (finding, head) => {
    const { id, body, severity, agent, line: number, madeOn, isLost } = finding;
    const where = isLost ? (number === null ? "" : `Line ${number}`) : whereText(finding);
    const stale = madeOn === head ? [] : [make("span", { className: "tag", textContent: `Made on ${madeOn.slice(0, 7)}, there are new commits since` })];
    const keep = isLost
      ? [button("Place it", () => pickPlace(finding)), button("Move it to the summary", () => once(finding, async () => (await addToSummary(`\`${finding.name}\`${number === null ? "" : `, line ${number}`}`, "", finding.body)) && handled(finding)))]
      : [button("Keep", () => once(finding, async () => (await writeComment(finding, body)) && handled(finding)), { title: "Makes it a comment of yours, to edit and send with your review" })];
    return make("section", { className: "finding" },
      make("p", { className: "where" }, make("span", { className: `severity severity-${severity}`, textContent: severity }), `Found by ${agent}`, make("span", { className: "by", textContent: where }), ...stale),
      make("p", { className: "text", textContent: body }),
      make("p", {}, ...keep, button("Discard", () => handled(finding))));
  };
  const handled = async (finding) => {
    try {
      const answer = await post("finding", { handled: finding.id });
      if (!answer.ok) return say(answer.error);
    } catch {
      return say(SILENT);
    }
    handledHere.add(finding.id);
    findings.get(finding.id)?.box.remove(); // It can have been read again since.
    findings.delete(finding.id);
    listLostFindings();
  };
  // Those the diff has no line for, and files that can't be read, are above it.
  const lostFindings = listAbove("lost-findings", true);
  const listLostFindings = () => {
    const lost = [...findings.values()].filter((finding) => finding.isLost);
    if (!diff.querySelector(".above") || (!lost.length && !problems.length)) return lostFindings.hide();
    const title = lost.length ? `${plural(lost.length, "finding")} on code that isn’t in the diff` : "Findings that can’t be read";
    const items = lost.flatMap(({ name, box }) => [make("p", { className: "name", textContent: name }), box]);
    const unread = problems.map(({ agent, path, reason }) => make("p", { className: "reason" }, `What ${agent} found can’t be read. ${reason} It is in ${path}`));
    lostFindings.show(title, [...unread, ...items]);
  };

  // Files you marked as viewed: GitHub knows, and nothing else does. They are folded.
  let viewed = new Set();
  let changedSince = new Set(); // Since you viewed them.
  // When you marked each one here: an answer about them that was asked for before can lack it.
  const markedAt = new Map();
  let clock = 0;
  const showViewed = (file) => {
    const [isViewed, isChanged] = [viewed.has(file.dataset.file), changedSince.has(file.dataset.file)];
    const label = file.querySelector(".viewed");
    label.querySelector("input").checked = isViewed;
    label.classList.toggle("changed", isChanged);
    label.lastChild.textContent = isChanged ? " Changed since you viewed it" : " Viewed";
    linkOf(file).classList.toggle("is-viewed", isViewed);
    linkOf(file).classList.toggle("is-changed", isChanged);
    if (isViewed && !isFolded(file) && !file.contains(document.activeElement?.closest("textarea"))) fold(file, true);
  };
  const countLeft = () => {
    if (!$("files-left")) return;
    const left = files().filter((file) => !viewed.has(file.dataset.file)).length;
    $("files-left").textContent = left === files().length ? "" : left ? `, ${left} left` : ", all viewed";
  };
  let viewedAskedAt = 0;
  const loadViewed = async () => {
    const asked = (viewedAskedAt = ++clock);
    try {
      const answer = await (await server.get(`${review}/viewed`)).json();
      if (asked !== viewedAskedAt) return; // A later one has the last word.
      if (answer.error) return say(answer.error);
      const marked = [...markedAt].filter(([, at]) => at > asked).map(([name]) => name);
      const read = (names, here) => new Set([...names.filter((name) => !marked.includes(name)), ...marked.filter((name) => here.has(name))]);
      [viewed, changedSince] = [read(answer.viewed, viewed), read(answer.changed, changedSince)];
    } catch {
      return; // The diff says that gh-tracker doesn't answer.
    }
    keepPlace(placeViewed);
  };
  const placeViewed = () => {
    const isMarked = (file) => !!file.querySelector(".viewed.changed, .viewed :checked");
    for (const file of files()) if (viewed.has(file.dataset.file) || changedSince.has(file.dataset.file) || isMarked(file)) showViewed(file);
    countLeft();
  };
  const markViewed = async (file) => {
    const box = file?.querySelector(".viewed input");
    if (!box || box.disabled) return;
    if (!viewed.has(file.dataset.file) && !news.hidden) { // GitHub would take it for the latest.
      showViewed(file);
      return say("It has new commits, and files are marked as viewed at the latest one.", button("Show the latest commit", showLatest));
    }
    const [name, isViewed, wasChanged] = [file.dataset.file, !viewed.has(file.dataset.file), changedSince.has(file.dataset.file)];
    const mark = (is, changed) => {
      is ? viewed.add(name) : viewed.delete(name);
      changed ? changedSince.add(name) : changedSince.delete(name);
      const file = fileNamed(name); // The diff can have been replaced since.
      if (file) showViewed(file);
      if (file && !is && isFolded(file)) fold(file, false);
      countLeft();
    };
    markedAt.set(name, Infinity); // Until GitHub took it.
    mark(isViewed, false);
    goOnFrom(file);
    box.disabled = true;
    let problem = null;
    try {
      problem = (await post("viewed", { file: name, viewed: isViewed })).error ?? null;
    } catch {
      problem = SILENT;
    }
    box.disabled = false;
    if (!problem) return void markedAt.set(name, ++clock);
    markedAt.delete(name);
    keepPlace(() => mark(!isViewed, wasChanged));
    if (problem !== SILENT) { // GitHub can have taken it, when its answer was lost.
      await loadViewed();
      keepPlace(() => mark(viewed.has(name), changedSince.has(name)));
    }
    say(problem);
  };
  diff.addEventListener("change", (event) => event.target.matches(".viewed input") && markViewed(event.target.closest(".file")));

  // What others see is only ever sent from a button, or ⌘Enter in its form.
  const link = (href, textContent) => Object.assign(document.createElement("a"), { href, textContent });
  const sendingKey = (event) => event.key === "Enter" && (event.metaKey || event.ctrlKey);
  const finishing = $("finishing");
  const finishForm = finishing.querySelector("form");
  const nameVerdict = () => { finishForm.querySelector("[type=submit]").textContent = `${finishForm.querySelector(":checked").dataset.send} on GitHub`; };
  const refuse = (text, ...more) => {
    const place = finishForm.querySelector(".refusal");
    place.replaceChildren(text, ...more);
    place.hidden = !text;
  };
  const openFinishing = () => {
    if (!$("finish") || !headShown()) return;
    for (const input of finishForm.elements.verdict) input.disabled = "own" in $("finish").dataset && input.value !== "COMMENT";
    finishing.querySelector(".sent")?.remove();
    finishForm.hidden = false;
    nameVerdict();
    finishing.showModal();
    finishForm.elements.summary.focus();
  };
  const sendReview = async (despiteNewCommits = false) => {
    const submit = finishForm.querySelector("[type=submit]");
    if (submit.disabled) return;
    submit.disabled = true;
    refuse("");
    try {
      await Promise.all([...unsaved].map((saving) => saving.now()));
      if (unsaved.size) return refuse("Some of what you wrote isn’t saved, so nothing was sent. Close this to see why.");
      const { verdict, summary } = finishForm.elements;
      const comments = Object.fromEntries(written().map(({ id, body }) => [id, body]));
      const answer = await post("send", { verdict: verdict.value, summary: summary.value, was: summarySaving.was(), comments, ...versionShown(), despiteNewCommits });
      if (answer.ok) return showSent(answer.next);
      if (answer.isStale) await loadDrafts();
      const more = [];
      if (answer.pending) more.push(" ", Object.assign(link(answer.pending, "Open it ↗"), { target: "_blank", rel: "noopener" }));
      if (answer.head) {
        const see = () => {
          finishing.close();
          refuse("");
          loadDiff(answer.head);
        };
        more.push(button("Show them", see), button("Send anyway, for the commits you see", () => sendReview(true)));
      }
      refuse(answer.error, ...more);
    } catch {
      refuse(SILENT);
    } finally {
      submit.disabled = false;
    }
  };
  const showSent = (next) => {
    finishForm.reset();
    finishForm.hidden = true;
    const sent = Object.assign(document.createElement("div"), { className: "sent" });
    const [title, onward] = [document.createElement("h2"), document.createElement("p")];
    title.textContent = "Your review was sent.";
    onward.append(...(next ? ["Next: ", link(next.address, next.title)] : ["Nothing else waits for your review. ", link(listAddress ?? "/?view=reviews", "Back to the list")]));
    sent.append(title, onward);
    finishing.append(sent);
    onward.querySelector("a").focus();
    loadDetails();
    loadDrafts();
  };
  const summarySaving = textSaver("summary", finishForm.querySelector(".saved"));
  finishForm.elements.summary.addEventListener("input", (event) => summarySaving.change(event.target.value));
  finishForm.addEventListener("change", nameVerdict);
  finishForm.addEventListener("submit", (event) => {
    event.preventDefault();
    sendReview();
  });
  finishForm.addEventListener("keydown", (event) => {
    if (!sendingKey(event)) return;
    event.preventDefault();
    sendReview();
  });
  finishForm.querySelector(".cancel").addEventListener("click", () => finishing.close());
  document.addEventListener("click", (event) => event.target.closest("#finish") && openFinishing());

  // New commits never replace the ones on screen by themselves: a line says they are there, and shows them when asked.
  const news = $("news");
  const checkNews = async () => {
    const shown = headShown();
    if (!shown) return;
    try {
      loadFindings().catch(() => {}); // An agent can have written some.
      const { head, count } = await (await server.get(`${review}/news?shown=${shown}`)).json();
      news.hidden = head === shown;
      news.dataset.head = head;
      news.querySelector("span").textContent = count === 0 ? "Its last commits were removed since you opened this." : `${count ? plural(count, "new commit") : "New commits"} since you opened this.`;
      news.querySelector("button").textContent = count === 0 ? "Show it without them" : "Show them";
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

  // Keys do nothing while you type, and none sends anything to GitHub but v. Escape closes what is open.
  const KEYS = [
    { keys: ["j", "k"], text: "j / k", does: "Next / previous file", run: (key) => step(key === "j" ? 1 : -1) },
    { keys: ["n", "p"], text: "n / p", does: "Next / previous change", run: (key) => stepChange(key === "n" ? 1 : -1) },
    { keys: ["ArrowDown", "ArrowUp"], text: "↓ / ↑", does: "Move the current line, once n or p has set one; with Shift, select a range", run: (key, event) => stepLine(key === "ArrowDown" ? 1 : -1, event.shiftKey) },
    { keys: ["J", "K"], text: "J / K", does: "Next / previous commit", run: (key) => stepCommit(key === "J" ? 1 : -1) },
    { keys: ["l"], text: "l", does: "Switch between a single diff and one file at a time", run: () => switchLayout() },
    { keys: ["s"], text: "s", does: "Switch between unified and side by side", run: () => switchView("ght-review-view", "split") },
    { keys: ["w"], text: "w", does: "Show every whitespace change, or hide those you chose to", run: () => switchWhitespace() },
    { keys: ["e"], text: "e", does: "Fold or unfold the file", run: () => toggleFold(currentFile()) },
    { keys: ["m"], text: "m", does: "Show more lines around the change", run: () => showAround() },
    { keys: ["o"], text: "o", does: "Open or close the list of commits", run: () => listCommits(!commitsOpen) },
    { keys: ["t"], text: "t", does: "Switch the files between list and tree", run: () => switchFiles() },
    { keys: ["u"], text: "u", does: "Switch between what’s new since your last review and the whole diff", run: () => (query().has("since") ? showWhole() : showSince()) },
    { keys: ["c", "C"], text: "c / C", does: "Comment on the current line or range / on the file", run: (key) => comment(key === "C" ? currentFile() : undefined) },
    { keys: ["r"], text: "r", does: "Reply to the current thread: on the current line, or on screen", run: () => replyHere() },
    { keys: ["v"], text: "v", does: "Mark the file as viewed or not", run: () => markViewed(currentFile()) },
    { keys: ["d"], text: "d", does: "List your drafts", run: () => listDrafts() },
    { keys: ["f"], text: "f", does: "Filter the list of files", run: () => $("file-filter")?.focus() },
    { keys: ["/"], text: "/", does: "Search the whole pull request", run: () => openSearch() },
    { keys: ["i"], text: "i", does: "All images on one screen", run: () => showImages() },
    { keys: ["h"], text: "h", does: "Open or close the description and the conversation", run: () => toggleDetails() },
    { keys: ["a"], text: "a", does: "Finish the review: pick a verdict and write the summary", run: () => openFinishing() },
    { keys: [], text: "⌘Enter", does: "Send, from the form you are in" },
    { keys: ["?"], text: "?", does: "List the keys", run: () => showKeys() },
    { keys: ["Escape"], text: "Esc", does: "Close what is open", run: () => escape() },
  ];
  const toggleDetails = () => {
    // The diff gets wider or narrower, and its lines wrap elsewhere: the one in the middle of the screen stays there.
    const { left = 0, width = 0 } = main()?.getBoundingClientRect() ?? {};
    const row = document.elementFromPoint(left + width / 2, innerHeight / 2)?.closest(".line, .file");
    const top = row?.getBoundingClientRect().top;
    const isStill = isWhereYouWent();
    const hidden = document.body.classList.toggle("without-details");
    if (row) scrollBy(0, row.getBoundingClientRect().top - top);
    if (isStill) stay();
    remember(localStorage, "ght-review-details", hidden ? "hidden" : null);
  };
  document.body.classList.toggle("without-details", recall(localStorage, "ght-review-details") === "hidden");
  const showKeys = () => {
    const dialog = $("keys");
    if (dialog.open) return dialog.close();
    const list = document.createElement("dl");
    for (const { text, does } of KEYS) {
      const [term, description] = [document.createElement("dt"), document.createElement("dd")];
      for (const part of text.split(" / ")) term.append(Object.assign(document.createElement("kbd"), { textContent: part }), " ");
      description.textContent = does;
      list.append(term, description);
    }
    dialog.replaceChildren(list);
    dialog.showModal();
  };
  $("keys").addEventListener("click", (event) => event.target === $("keys") && $("keys").close());
  document.addEventListener("click", (event) => event.target.closest("#show-keys") && showKeys());
  const escape = () => {
    const filter = $("file-filter");
    if (placing) {
      place(null);
      $("said").hidden = true;
    } else if (filter?.value) {
      filter.value = "";
      filterFiles();
    } else {
      clearLine();
    }
  };
  document.addEventListener("keydown", (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Escape" && whitespaceMenu.matches(":popover-open")) return; // It closes by itself.
    const isSlider = event.target.matches("input[type=range]"); // It only takes these keys.
    const typing = isSlider ? /^(Arrow|Page|Home$|End$|Escape$)/.test(event.key) : event.target.matches("input, textarea, select, [contenteditable]");
    if (typing) {
      if (event.key === "Escape") event.target.blur();
      return;
    }
    if (document.querySelector("dialog:modal") && !(event.key === "?" && $("keys").open) && !(event.key === "i" && gallery.open)) return; // It closes on Escape by itself.
    const entry = KEYS.find(({ keys }) => keys.includes(event.key));
    if (entry && entry.run(event.key, event) !== false) event.preventDefault();
  });

  takeThreads(); // As last read.
  updateTimes();
  for (const area of [general.querySelector("textarea"), finishForm.elements.summary]) area.readOnly = true;
  loadDrafts(); // The diff can take a while. They are read again then, for their place on it.
  Promise.all([loadDiff(), loadDetails()]).then(checkNews);
})();
