// Zig, for highlight.js: only what the diff colours.

hljs.registerLanguage("zig", (hljs) => ({
  name: "Zig",
  keywords: {
    keyword: "addrspace align allowzero and anyframe anytype asm async await break callconv catch comptime const continue defer else enum errdefer "
      + "error export extern fn for if inline linksection noalias noinline nosuspend opaque or orelse packed pub resume return struct suspend switch "
      + "test threadlocal try union unreachable usingnamespace var volatile while",
    literal: "true false null undefined",
  },
  contains: [
    hljs.C_LINE_COMMENT_MODE,
    { scope: "string", match: /\\\\.*/ }, // Each line of a multi-line string starts with \\.
    { match: /@"(?:\\.|[^"\\\n])*"/ }, // A name, in spite of the quotes.
    { scope: "string", begin: /"/, end: /"|$/, contains: [hljs.BACKSLASH_ESCAPE] },
    { scope: "string", match: /'(?:\\.[^'\n]*|[^'\\\n]+)'/ },
    { scope: "built_in", match: /@[A-Za-z_]\w*/ },
    { scope: "number", match: /\b(?:0x[\da-fA-F_]+(?:\.[\da-fA-F_]+)?(?:[pP][+-]?[\d_]+)?|0o[0-7_]+|0b[01_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?[\d_]+)?)\b/ },
    { match: /\.{2,}|\.[A-Za-z_]\w*/ }, // Ranges, then members: .type is only a name.
    {
      scope: "type", // Before a colon, it is the name of a field.
      match: /\b(?:[iu]\d+|f(?:16|32|64|80|128)|[iu]size|bool|void|noreturn|type|anyerror|anyopaque|comptime_(?:int|float)|c_(?:char|u?short|u?int|u?long|u?longlong|longdouble))\b(?!\s*:)/,
    },
  ],
}));
