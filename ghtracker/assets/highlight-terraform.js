// Terraform and the rest of HCL, for highlight.js: only what the diff colours.

hljs.registerLanguage("terraform", (hljs) => {
  const NAME = /[A-Za-z_][\w-]*/;
  const COMMENTS = [hljs.HASH_COMMENT_MODE, hljs.C_LINE_COMMENT_MODE, hljs.C_BLOCK_COMMENT_MODE];
  const KEYWORDS = {
    $pattern: NAME,
    keyword: "for in if else endif endfor",
    literal: "true false null",
    type: "string number bool any list map set object tuple optional",
  };
  // ${…} and %{…} hold code, with strings and braces of its own. $${ and %%{ are only text.
  const CODE = [];
  const ESCAPED = { match: /\$\$\{|%%\{/ };
  const TEMPLATE = { scope: "subst", begin: /[$%]\{/, end: /\}/, keywords: KEYWORDS, contains: CODE };
  const BRACES = { begin: /\{/, end: /\}/, keywords: KEYWORDS, contains: CODE };
  const STRING = { scope: "string", begin: /"/, end: /"|$/, contains: [hljs.BACKSLASH_ESCAPE, ESCAPED, TEMPLATE] };
  const markers = []; // Of the heredocs it is in: the code in one can hold another.
  const HEREDOC = {
    scope: "string",
    begin: /<<-?[ \t]*([A-Za-z_][\w-]*)[ \t]*$/,
    end: /^[ \t]*([A-Za-z_][\w-]*)[ \t]*$/,
    "on:begin": ([, marker]) => { markers.push(marker); },
    "on:end": ([, marker], response) => {
      if (marker === markers.at(-1)) markers.pop();
      else response.ignoreMatch();
    },
    contains: [ESCAPED, TEMPLATE],
  };
  const NUMBER = { scope: "number", match: /\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/ };
  // Names that can be the same as a keyword or a type: of an attribute being set, and after a point.
  const PLAIN = { match: /(?<![\w-])[A-Za-z_][\w-]*(?=[ \t]*=(?![=>]))/ };
  const MEMBER = { match: /\.[A-Za-z_][\w-]*/ };
  CODE.push(...COMMENTS, STRING, HEREDOC, NUMBER, PLAIN, MEMBER, BRACES);
  // The name of a block, then its labels: resource "aws_instance" "web" {
  const BLOCK = { match: [/^[ \t]*/, NAME, /(?=(?:[ \t]+(?:"[^"\n]*"|[A-Za-z_][\w-]*))*[ \t]*\{)/], scope: { 2: "keyword" } };
  return { name: "Terraform", aliases: ["tf", "tfvars", "hcl"], keywords: KEYWORDS, contains: [...COMMENTS, STRING, HEREDOC, NUMBER, BLOCK, PLAIN, MEMBER] };
});
