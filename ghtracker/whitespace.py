"""Decides which whitespace changes a diff hides, by language."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import reduce
from operator import or_

from .git.diffs import Whitespace


class Language(Enum):
    """Its name, and its files: by extension, or by name for those that have none."""

    BASH = "Shell", ".sh .bash .zsh .fish .bashrc .zshrc .profile"
    BATCH = "Batch", ".bat .cmd"
    C = "C", ".c .h"
    C_SHARP = "C#", ".cs .csx"
    CLOJURE = "Clojure", ".clj .cljs .cljc .edn"
    CMAKE = "CMake", ".cmake cmakelists.txt"
    COFFEESCRIPT = "CoffeeScript", ".coffee"
    CPP = "C++", ".cc .cpp .cxx .hh .hpp .hxx .ino .ipp"
    CSS = "CSS", ".css"
    CSV = "CSV", ".csv .tsv"
    DART = "Dart", ".dart"
    DOCKERFILE = "Dockerfile", ".dockerfile dockerfile containerfile"
    ELIXIR = "Elixir", ".ex .exs .eex .heex"
    ELM = "Elm", ".elm"
    ERB = "ERB", ".erb"
    ERLANG = "Erlang", ".erl .hrl"
    F_SHARP = "F#", ".fs .fsi .fsx"
    GO = "Go", ".go"
    GRADLE = "Gradle", ".gradle"
    GRAPHQL = "GraphQL", ".graphql .graphqls .gql"
    GROOVY = "Groovy", ".groovy jenkinsfile"
    HASKELL = "Haskell", ".hs .hsc .lhs"
    HCL = "Terraform", ".tf .tfvars .hcl"
    HTML = "HTML", ".html .htm .xhtml"
    INI = "INI", ".ini .cfg .conf .properties .editorconfig .gitconfig"
    JAVA = "Java", ".java"
    JAVASCRIPT = "JavaScript", ".js .jsx .cjs .mjs"
    JSON = "JSON", ".json .jsonc .json5 .jsonl .geojson .webmanifest .resolved"
    JULIA = "Julia", ".jl"
    KOTLIN = "Kotlin", ".kt .kts"
    LESS = "Less", ".less"
    LUA = "Lua", ".lua"
    MAKEFILE = "Makefile", ".mk .mak .make makefile gnumakefile"
    MARKDOWN = "Markdown", ".md .markdown .mdown .mdx .mkd"
    NIM = "Nim", ".nim .nims .nimble"
    NIX = "Nix", ".nix"
    NOTEBOOK = "Jupyter notebook", ".ipynb"
    OBJECTIVE_C = "Objective-C", ".m .mm"
    OCAML = "OCaml", ".ml .mli"
    PERL = "Perl", ".pl .pm"
    PHP = "PHP", ".php"
    POWERSHELL = "PowerShell", ".ps1 .psd1 .psm1"
    PROTOBUF = "Protocol Buffers", ".proto"
    PUG = "Pug", ".pug .jade"
    PYTHON = "Python", ".py .pyi .pyw"
    R = "R", ".r .rmd"
    RESTRUCTURED_TEXT = "reStructuredText", ".rst"
    RUBY = "Ruby", ".rb .rake .gemspec .podspec .ru gemfile podfile rakefile fastfile brewfile"
    RUST = "Rust", ".rs"
    SASS = "Sass", ".sass"
    SCALA = "Scala", ".scala .sbt .sc"
    SCSS = "SCSS", ".scss"
    SQL = "SQL", ".sql"
    STARLARK = "Starlark", ".bzl .bazel .star BUILD WORKSPACE"  # In capitals: `build` is often a script.
    SVELTE = "Svelte", ".svelte"
    SWIFT = "Swift", ".swift"
    TEXT = "Text", ".txt"
    TOML = "TOML", ".toml"
    TYPESCRIPT = "TypeScript", ".ts .tsx .cts .mts"
    VISUAL_BASIC = "Visual Basic", ".vb"
    VUE = "Vue", ".vue"
    XML = "XML", ".xml .plist .storyboard .xib .entitlements .svg .xsd .xsl .csproj .fsproj .vbproj .props .targets .xcscheme .xcworkspacedata"
    YAML = "YAML", ".yaml .yml"
    ZIG = "Zig", ".zig"
    OTHER = "", ""  # All those not above.

    def __init__(self, title: str, files: str) -> None:
        self.title = title
        self.files = files

    @classmethod
    def of(cls, path: str) -> Language:
        exact = path.rpartition("/")[2]
        name = exact.lower()
        extension = f".{name.rpartition('.')[2]}" if "." in name else ""
        candidates = (exact, name, extension, name.partition(".")[0])  # The last one for Dockerfile.dev.
        return next((_BY_FILE[candidate] for candidate in candidates if candidate in _BY_FILE), cls.OTHER)

    @property
    def key(self) -> str:
        """What the page and its requests call it."""
        return self.name.lower()

    @property
    def hidden_by_default(self) -> Whitespace:
        """What can't change the meaning of code in it, as far as that can be told from a language."""
        if self in (Language.MARKDOWN, Language.RESTRUCTURED_TEXT):  # A blank line ends a paragraph there, and spaces can have a meaning too.
            return Whitespace(0)
        return Whitespace.BLANK_LINES if self in _INDENTED else Whitespace.SPACING | Whitespace.BLANK_LINES


_BY_KEY = {language.key: language for language in Language}
_BY_FILE = {file: language for language in Language for file in language.files.split()}
# Where indentation is part of the code.
_INDENTED = frozenset({
    Language.PYTHON, Language.YAML, Language.MAKEFILE, Language.HASKELL, Language.F_SHARP, Language.NIM, Language.PUG, Language.SASS, Language.COFFEESCRIPT, Language.ELM, Language.STARLARK,
})


@dataclass(frozen=True)
class WhitespaceView:
    """What you chose to hide."""

    chosen: tuple[tuple[Language, Whitespace], ...] = ()  # For languages where it isn't the default.
    is_all_shown: bool = False  # For now, whatever you chose.

    @classmethod
    def read(cls, choices: str, is_all_shown: bool) -> WhitespaceView:
        """From what the page keeps, like `python.spacing.blank_lines,swift`: each language, then what to hide in it."""
        chosen = []
        for language, *kinds in (choice.split(".") for choice in choices.split(",")):
            if language in _BY_KEY:
                hidden = [kind for kind in Whitespace if kind.key in kinds]
                chosen.append((_BY_KEY[language], reduce(or_, hidden, Whitespace(0))))
        return cls(tuple(chosen), is_all_shown)

    @property
    def choices(self) -> str:
        return ",".join(".".join((language.key, *(kind.key for kind in hidden))) for language, hidden in self.chosen)

    def preferred(self, language: Language) -> Whitespace:
        return dict(self.chosen).get(language, language.hidden_by_default)

    def hidden_in(self, path: str) -> Whitespace:
        return Whitespace(0) if self.is_all_shown else self.preferred(Language.of(path))
