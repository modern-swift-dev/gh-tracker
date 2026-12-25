// Colours code in the background, a whole version of a file at a time. It answers with where the colours go, never with
// HTML: what is in the file stays text.

importScripts(
  "highlight.min.js", "highlight-dockerfile.min.js", "highlight-gradle.min.js", "highlight-cmake.min.js",
  "highlight-terraform.js", "highlight-zig.js",
);

const MOST_LINES = 10_000;
const MOST_BYTES = 2_000_000;

// highlight.js finds most languages by their file extension. These are the names it doesn't know, or the closest language
// it has: what follows the last point, or a whole name without one.
const LANGUAGES = {
  m: "objectivec", storyboard: "xml", xib: "xml", entitlements: "xml",
  gemfile: "ruby", podfile: "ruby", rakefile: "ruby", fastfile: "ruby", brewfile: "ruby", rake: "ruby", ru: "ruby",
  pyi: "python", pyw: "python", bzl: "python", bazel: "python", star: "python",
  resolved: "json", jsonl: "json", json5: "json", geojson: "json", webmanifest: "json", ipynb: "json",
  xcscheme: "xml", xcworkspacedata: "xml", csproj: "xml", fsproj: "xml", vbproj: "xml", props: "xml", targets: "xml", htm: "xml", vue: "xml", svelte: "xml",
  bashrc: "bash", zshrc: "bash", profile: "bash", fish: "bash",
  cfg: "ini", conf: "ini", properties: "ini", editorconfig: "ini", gitconfig: "ini", xcconfig: "ini",
  ino: "cpp", ipp: "cpp", csx: "csharp", graphqls: "graphql", mdx: "markdown", mdown: "markdown", rmd: "r",
  makefile: "makefile", gnumakefile: "makefile", dockerfile: "dockerfile", containerfile: "dockerfile",
};
// These only count as the whole name: meson.build isn't Bazel's.
const WHOLE_NAMES = { build: "python", workspace: "python", "cmakelists.txt": "cmake" };
const languageOf = (name) => {
  const whole = name.toLowerCase();
  const words = whole.split(".");
  const word = words.at(-1);
  const language = WHOLE_NAMES[whole] ?? LANGUAGES[word] ?? (words.length > 1 ? word : "");
  if (hljs.getLanguage(language)) return language;
  return /^(docker|container)file$/.test(words[0]) ? "dockerfile" : null; // Like Dockerfile.dev.
};
// It tells many kinds of code apart. A few colours are enough, and the others stay plain.
const COLOURS = ["comment", "keyword", "string", "number", "type"];
const KINDS = {
  comment: "comment", quote: "comment",
  keyword: "keyword", literal: "keyword", meta: "keyword", section: "keyword", bullet: "keyword", name: "keyword", "selector-tag": "keyword",
  string: "string", regexp: "string", code: "string", link: "string",
  number: "number", symbol: "number",
  type: "type", built_in: "type", "title.class": "type", attr: "type", attribute: "type", property: "type", "selector-class": "type", "selector-id": "type",
};
const colourOf = ({ scope = "" }, around) => {
  if (scope === "subst" || scope.startsWith("language:")) return -1; // Code inside a string, or inside another language's.
  const kind = KINDS[scope] ?? KINDS[scope.split(".").slice(0, 2).join(".")] ?? KINDS[scope.split(".")[0]];
  return kind ? COLOURS.indexOf(kind) : around;
};

// `tokens` has three numbers for each part of a line to colour: where it starts, where it ends, and its colour. Those of
// line n go from starts[n - 1] to starts[n].
const colour = (text, language) => {
  const starts = [0];
  const tokens = [];
  let column = 0;
  const walk = (node, inside) => {
    if (typeof node !== "string") {
      const its = colourOf(node, inside);
      for (const child of node.children) walk(child, its);
      return;
    }
    for (const [index, part] of node.split("\n").entries()) {
      if (index) {
        starts.push(tokens.length);
        column = 0;
      }
      if (inside >= 0 && part) tokens.push(column, column + part.length, inside);
      column += part.length;
    }
  };
  walk(hljs.highlight(text, { language, ignoreIllegals: true })._emitter.rootNode, -1);
  starts.push(tokens.length);
  return { starts: Uint32Array.from(starts), tokens: Uint32Array.from(tokens) };
};

const read = async (name, address) => {
  const language = languageOf(name);
  if (!language) return null;
  const response = await fetch(address);
  if (!response.ok || Number(response.headers.get("Content-Length")) > MOST_BYTES) return null;
  const text = new TextDecoder("utf-8", { ignoreBOM: true }).decode(await response.arrayBuffer());
  return text.split("\n", MOST_LINES + 2).length > MOST_LINES + 1 ? null : colour(text, language);
};

onmessage = async ({ data: { name, address } }) => {
  let colours = null;
  try {
    colours = await read(name, address);
  } catch {} // It stays plain.
  postMessage(colours, colours ? [colours.starts.buffer, colours.tokens.buffer] : []);
};
