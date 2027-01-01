// The one way that pages send requests to gh-tracker: the list, a review and an issue's page. Only highlight-worker.js reads a file
// by itself: it isn't in a page.
const server = (() => {
  const SILENT = "gh-tracker doesn’t answer. Is it still running?";
  class NoAnswer extends Error {
    constructor() { super(SILENT); }
  }
  const send = async (address, options) => {
    try {
      return await fetch(address, options);
    } catch {
      throw new NoAnswer();
    }
  };

  // The token proves that a request comes from gh-tracker's own page. A restart changes it: this page then has the new one.
  const token = document.querySelector('meta[name="ght-token"]');
  const renewToken = async () => {
    const page = new DOMParser().parseFromString(await (await send(location.pathname)).text(), "text/html");
    token.content = page.querySelector('meta[name="ght-token"]')?.content ?? token.content;
  };

  const parsed = async (response) => {
    try {
      return { ok: response.ok, ...(await response.json()) };
    } catch {
      throw new NoAnswer(); // It stopped before the end.
    }
  };
  const sendWithToken = async (address, type, body, isLeaving) => {
    const ask = () => send(address, { method: "POST", headers: { "Content-Type": type, "X-GHT-Token": token.content }, body, keepalive: isLeaving });
    let response = await ask();
    if (response.status === 403) { // The token was refused, so nothing was done: trying again is safe.
      await renewToken();
      response = await ask();
    }
    return parsed(response);
  };
  // Resolves to gh-tracker's answer, with `ok` false and an `error` when it refused. Rejects with NoAnswer without one.
  // `isLeaving` is for what must arrive though the page closes.
  const post = (address, body = {}, isLeaving = false) => {
    if (isLeaving) leaving.push([address, body]);
    return sendWithToken(address, "application/json", JSON.stringify(body), isLeaving);
  };
  let leaving = [];
  // What was sent that way since this was last asked: each address and body.
  const sentLeaving = () => {
    const sent = leaving;
    leaving = [];
    return sent;
  };
  // The same, with a file as the body.
  const upload = (address, file) => sendWithToken(address, "application/octet-stream", file, false);
  // `change` and `read`, a post and a get, also reject when gh-tracker refused, with its reason.
  const orThrow = ({ ok, error, ...answer }) => {
    if (!ok) throw new Error(error);
    return answer;
  };
  const change = async (address, body) => orThrow(await post(address, body));
  const read = async (address) => orThrow(await parsed(await send(address)));
  return { SILENT, NoAnswer, get: (address) => send(address), read, post, sentLeaving, upload, change };
})();
