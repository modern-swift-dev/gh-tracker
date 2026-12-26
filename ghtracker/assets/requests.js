// The one way that pages send requests to gh-tracker, on the list and in a review.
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

  // Resolves to gh-tracker's answer, with `ok` false and an `error` when it refused. Rejects with NoAnswer without one.
  // `isLeaving` is for what must arrive though the page closes.
  const post = async (address, body = {}, isLeaving = false) => {
    const ask = () => send(address, { method: "POST", headers: { "Content-Type": "application/json", "X-GHT-Token": token.content }, body: JSON.stringify(body), keepalive: isLeaving });
    let response = await ask();
    if (response.status === 403) { // The token was refused, so nothing was done: trying again is safe.
      await renewToken();
      response = await ask();
    }
    try {
      return { ok: response.ok, ...(await response.json()) };
    } catch {
      throw new NoAnswer(); // It stopped before the end.
    }
  };
  // The same, but rejects with the reason when it refused too.
  const change = async (address, body) => {
    const { ok, error, ...answer } = await post(address, body);
    if (!ok) throw new Error(error);
    return answer;
  };
  return { SILENT, NoAnswer, get: (address) => send(address), post, change };
})();
