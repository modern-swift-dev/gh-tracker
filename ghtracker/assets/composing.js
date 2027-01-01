// What a review's page and an issue's share: what you write is saved as you type, and sent once that is done.
const composing = (() => {
  const { SILENT } = server;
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
    // `text` is what gh-tracker has, and `now` what the box does: something else when you typed before the scripts ran.
    const startFrom = (text, now = text) => {
      known = [text];
      if (saving.problem) {
        saving.problem = null;
        status.textContent = "";
        status.classList.remove("failed");
      }
      if (now !== text) saving.change(now);
    };
    const wasSent = () => {
      edits++; // What is being read again can still have it.
      startFrom("");
    };
    return Object.assign(saving, { startFrom, wasSent, was: () => known, drop, status });
  };
  // What you typed right before leaving is sent as the page closes, which is once the next one has come. A page that you
  // reloaded then lacks it, as does the page of what you were replying to on the list: it makes sure that gh-tracker has it,
  // and loads itself again.
  addEventListener("pagehide", () => {
    for (const saving of unsaved) saving.leave();
    const sent = server.sentLeaving();
    if (sent.length) reading.remember(sessionStorage, "ght-left", JSON.stringify({ page: location.pathname, at: performance.timeOrigin + performance.now(), sent }));
  });
  const left = JSON.parse(reading.recall(sessionStorage, "ght-left"));
  reading.remember(sessionStorage, "ght-left", null);
  const isHere = left?.page === location.pathname || left?.sent.some(([address]) => address.startsWith(`${location.pathname}/`));
  if (isHere && left.at >= performance.timeOrigin) { // This one was asked for before that.
    Promise.allSettled(left.sent.map(([address, body]) => server.post(address, body))).then(() => location.reload());
  }
  addEventListener("beforeunload", (event) => [...unsaved].some((saving) => saving.problem) && event.preventDefault());

  const sendingKey = (event) => event.key === "Enter" && (event.metaKey || event.ctrlKey);

  // Sends what a form has, once what is written in `area` is saved: `post` is given its text and what it replaces. The
  // text is emptied once it was sent. Meanwhile, nothing can be pressed or written. A form without an `area` has no text
  // to send. Returns gh-tracker's answer, whose `error` the form shows, or null when nothing was asked of it: it is being
  // sent already, or a file of the `area` is still being uploaded.
  const send = async ({ area = null, saving = null, buttons, refusal }, post) => {
    if (buttons.some((button) => button.disabled) || area?.readOnly || (area && attaching.holds(refusal, area))) return null;
    const lock = (locked) => {
      for (const button of buttons) button.disabled = locked;
      if (area) area.readOnly = locked;
    };
    lock(true);
    refusal.hidden = true;
    await saving?.now();
    let answer = { error: saving?.problem };
    if (!saving?.problem) {
      try {
        answer = await post(area ? { body: area.value, was: saving.was() } : { body: "", was: [] });
        if (area && (answer.ok || answer.isCommentSent)) {
          area.value = saving.status.textContent = "";
          saving.wasSent();
        }
      } catch {
        answer = { error: SILENT };
      }
    }
    lock(false);
    refusal.textContent = answer.error ?? "";
    refusal.hidden = !answer.error;
    return answer;
  };

  return { unsaved, edits: () => edits, knowingSaver, sendingKey, send };
})();
