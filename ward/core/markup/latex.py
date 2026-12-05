"""Lightweight native LaTeX math parser & renderer (zero external dependencies).

Parses common LaTeX math into a small AST and renders to:
- plain Unicode (`latex_to_unicode`) for notifications, search, and plain-text copy,
- Pango markup (`latex_to_pango`) for inline math inside selectable Gtk.Labels,
- structured AST (`parse_latex`) for rich native display-math widgets (stacked fractions,
  big operators with limits, square roots with overbars, and matrices/cases).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import html


# --------------------------------------------------------------------------------------------------------- AST
@dataclass(slots=True)
class MathNode:
    pass


@dataclass(slots=True)
class MathSeq(MathNode):
    items: list[MathNode] = field(default_factory=list)


@dataclass(slots=True)
class MathText(MathNode):
    text: str
    italic: bool = False
    bold: bool = False
    mono: bool = False


@dataclass(slots=True)
class MathSubSup(MathNode):
    base: MathNode
    sub: MathNode | None = None
    sup: MathNode | None = None


@dataclass(slots=True)
class MathFrac(MathNode):
    num: MathNode
    den: MathNode


@dataclass(slots=True)
class MathSqrt(MathNode):
    radicand: MathNode
    index: MathNode | None = None


@dataclass(slots=True)
class MathBigOp(MathNode):
    symbol: str
    sub: MathNode | None = None
    sup: MathNode | None = None
    is_text: bool = False  # True for \lim, \max, \min, \sup, \inf


@dataclass(slots=True)
class MathAccent(MathNode):
    kind: str  # hat, bar, overline, vec, tilde, dot, ddot, underline
    body: MathNode


@dataclass(slots=True)
class MathMatrix(MathNode):
    rows: list[list[MathNode]]
    left: str = ""
    right: str = ""


# ----------------------------------------------------------------------------------------------------- Symbols
SYMBOLS: dict[str, str] = {
    # Greek lowercase
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ϵ",
    "varepsilon": "ε", "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ",
    "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "omicron": "ο", "pi": "π", "varpi": "ϖ", "rho": "ρ", "varrho": "ϱ",
    "sigma": "σ", "varsigma": "ς", "tau": "τ", "upsilon": "υ", "phi": "ϕ",
    "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    # Greek uppercase
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ",
    "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    # Binary operators & punctuation
    "pm": "±", "mp": "∓", "times": "×", "div": "÷", "cdot": "·", "cdots": "⋯",
    "ldots": "…", "dots": "…", "vdots": "⋮", "ddots": "⋱", "ast": "∗", "star": "⋆",
    "circ": "∘", "bullet": "•", "oplus": "⊕", "ominus": "⊖", "otimes": "⊗",
    "oslash": "⊘", "odot": "⊙", "dagger": "†", "ddagger": "‡", "setminus": "∖",
    "wr": "≀", "amalg": "⨿", "diamond": "⋄", "triangle": "△",
    # Relations
    "le": "≤", "leq": "≤", "leqslant": "≤", "ge": "≥", "geq": "≥", "geqslant": "≥",
    "ne": "≠", "neq": "≠", "approx": "≈", "equiv": "≡", "sim": "∼", "simeq": "≃",
    "cong": "≅", "propto": "∝", "ll": "≪", "gg": "≫", "prec": "≺", "succ": "≻",
    "preceq": "⪯", "succeq": "⪰", "subset": "⊂", "supset": "⊃", "subseteq": "⊆",
    "supseteq": "⊇", "nsubseteq": "⊈", "nsupseteq": "⊉", "in": "∈", "notin": "∉",
    "ni": "∋", "owns": "∋", "mid": "∣", "nmid": "∤", "parallel": "∥", "perp": "⊥",
    "models": "⊨", "vdash": "⊢", "dashv": "⊣", "asymp": "≍", "doteq": "≐",
    "triangleq": "≜", "colon": ":",
    # Set & logic
    "cup": "∪", "cap": "∩", "uplus": "⊎", "sqcap": "⊓", "sqcup": "⊔",
    "emptyset": "∅", "varnothing": "∅", "forall": "∀", "exists": "∃", "nexists": "∄",
    "neg": "¬", "lnot": "¬", "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨",
    "top": "⊤", "bot": "⊥", "therefore": "∴", "because": "∵", "qed": "∎",
    # Arrows
    "to": "→", "rightarrow": "→", "leftarrow": "←", "gets": "←",
    "leftrightarrow": "↔", "Rightarrow": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "implies": "⟹", "impliedby": "⟸", "iff": "⟺",
    "longrightarrow": "⟶", "longleftarrow": "⟵", "longleftrightarrow": "⟷",
    "mapsto": "↦", "longmapsto": "⟼", "uparrow": "↑", "downarrow": "↓",
    "updownarrow": "↕", "Uparrow": "⇑", "Downarrow": "⇓", "nearrow": "↗",
    "searrow": "↘", "swarrow": "↙", "nwarrow": "↖", "hookrightarrow": "↪",
    "hookleftarrow": "↩", "rightharpoonup": "⇀", "rightharpoondown": "⇁",
    # Calculus & misc math
    "infty": "∞", "partial": "∂", "nabla": "∇", "prime": "′", "degree": "°",
    "angle": "∠", "measuredangle": "∡", "hbar": "ℏ", "ell": "ℓ", "wp": "℘",
    "Re": "ℜ", "Im": "ℑ", "aleph": "ℵ", "beth": "ℶ", "gimel": "ℷ",
    "imath": "ı", "jmath": "ȷ", "flat": "♭", "natural": "♮", "sharp": "♯",
    "clubsuit": "♣", "diamondsuit": "♢", "heartsuit": "♡", "spadesuit": "♠",
    "checkmark": "✓",
    # Delimiters & spaces
    "langle": "⟨", "rangle": "⟩", "lceil": "⌈", "rceil": "⌉",
    "lfloor": "⌊", "rfloor": "⌋", "lbrace": "{", "rbrace": "}",
    "vert": "|", "Vert": "‖", "backslash": "\\",
    "quad": "  ", "qquad": "    ", ",": " ", ";": " ", ":": " ", "!": "", " ": " ",
    "{": "{", "}": "}", "%": "%", "$": "$", "&": "&", "#": "#", "_": "_",
}

SPACED_SYMBOLS: set[str] = {
    "pm", "mp", "times", "div", "cdot", "ast", "star", "circ",
    "oplus", "ominus", "otimes", "oslash", "odot", "setminus",
    "cup", "cap", "uplus", "sqcap", "sqcup", "land", "wedge", "lor", "vee",
    "le", "leq", "leqslant", "ge", "geq", "geqslant", "ne", "neq",
    "approx", "equiv", "sim", "simeq", "cong", "propto", "ll", "gg",
    "prec", "succ", "preceq", "succeq", "subset", "supset", "subseteq", "supseteq",
    "nsubseteq", "nsupseteq", "in", "notin", "ni", "owns", "mid", "nmid",
    "parallel", "perp", "models", "vdash", "dashv", "asymp", "doteq", "triangleq",
    "to", "rightarrow", "leftarrow", "gets", "leftrightarrow",
    "Rightarrow", "Leftarrow", "Leftrightarrow", "implies", "impliedby", "iff",
    "longrightarrow", "longleftarrow", "longleftrightarrow", "mapsto", "longmapsto",
}

BIG_OPS: dict[str, tuple[str, bool]] = {
    "sum": ("∑", False),
    "prod": ("∏", False),
    "coprod": ("∐", False),
    "int": ("∫", False),
    "iint": ("∬", False),
    "iiint": ("∭", False),
    "oint": ("∮", False),
    "bigcup": ("⋃", False),
    "bigcap": ("⋂", False),
    "bigvee": ("⋁", False),
    "bigwedge": ("⋀", False),
    "bigoplus": ("⨁", False),
    "bigotimes": ("⨂", False),
    "lim": ("lim", True),
    "limsup": ("lim sup", True),
    "liminf": ("lim inf", True),
    "sup": ("sup", True),
    "inf": ("inf", True),
    "max": ("max", True),
    "min": ("min", True),
    "argmax": ("arg max", True),
    "argmin": ("arg min", True),
}

FUNCTIONS: set[str] = {
    "sin", "cos", "tan", "cot", "sec", "csc",
    "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "coth",
    "log", "ln", "lg", "exp", "det", "dim", "gcd", "hom", "ker",
    "deg", "arg", "Pr", "mod", "bmod", "pmod", "tr", "rank", "span",
}

BLACKBOARD: dict[str, str] = {
    "A": "𝔸", "B": "𝔹", "C": "ℂ", "D": "𝔻", "E": "𝔼", "F": "𝔽", "G": "𝔾",
    "H": "ℍ", "I": "𝕀", "J": "𝕁", "K": "𝕂", "L": "𝕃", "M": "𝕄", "N": "ℕ",
    "O": "𝕆", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "S": "𝕊", "T": "𝕋", "U": "𝕌",
    "V": "𝕍", "W": "𝕎", "X": "𝕏", "Y": "𝕐", "Z": "ℤ",
}

CALLIGRAPHIC: dict[str, str] = {
    "A": "𝒜", "B": "ℬ", "C": "𝒞", "D": "𝒟", "E": "ℰ", "F": "ℱ", "G": "𝒢",
    "H": "ℋ", "I": "ℐ", "J": "𝒥", "K": "𝒦", "L": "ℒ", "M": "ℳ", "N": "𝒩",
    "O": "𝒪", "P": "𝒫", "Q": "𝒬", "R": "ℛ", "S": "𝒮", "T": "𝒯", "U": "𝒰",
    "V": "𝒱", "W": "𝒲", "X": "𝒳", "Y": "𝒴", "Z": "𝒵",
}

COMBINING_ACCENTS: dict[str, str] = {
    "hat": "\u0302", "widehat": "\u0302",
    "bar": "\u0304", "overline": "\u0304",
    "vec": "\u20d7",
    "tilde": "\u0303", "widetilde": "\u0303",
    "dot": "\u0307", "ddot": "\u0308",
    "acute": "\u0301", "grave": "\u0300",
    "check": "\u030c", "breve": "\u0306",
    "underline": "\u0332",
}

MATRIX_DELIMS: dict[str, tuple[str, str]] = {
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"),
    "Vmatrix": ("‖", "‖"),
    "matrix": ("", ""),
    "smallmatrix": ("(", ")"),
    "cases": ("{", ""),
    "dcases": ("{", ""),
    "aligned": ("", ""),
    "align": ("", ""),
    "align*": ("", ""),
    "gather": ("", ""),
    "gather*": ("", ""),
    "array": ("", ""),
}

_SUP_MAP = str.maketrans(
    "0123456789+-=()nijkabdefghlmoprstuvwxyzABDEGHIJKLMNOPRTUVW",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱʲᵏᵃᵇᵈᵉᶠᵍʰˡᵐᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ",
)
_SUB_MAP = str.maketrans(
    "0123456789+-=()aeoxhklmnpstijruv",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜᵢⱼᵣᵤᵥ",
)


# ------------------------------------------------------------------------------------------------------ Parser
class _Parser:
    def __init__(self, src: str):
        self.s = src
        self.n = len(src)
        self.i = 0

    def _skip_ws(self) -> None:
        while self.i < self.n and self.s[self.i].isspace():
            self.i += 1

    def _read_cmd(self) -> str:
        # assumes self.s[self.i] == '\\'
        self.i += 1
        if self.i >= self.n:
            return ""
        ch = self.s[self.i]
        if ch.isalpha():
            start = self.i
            while self.i < self.n and (self.s[self.i].isalpha() or self.s[self.i] == "*"):
                self.i += 1
            return self.s[start:self.i]
        self.i += 1
        return ch

    def _read_group_raw(self) -> str:
        self._skip_ws()
        if self.i >= self.n:
            return ""
        if self.s[self.i] != "{":
            if self.s[self.i] == "\\":
                return "\\" + self._read_cmd()
            ch = self.s[self.i]
            self.i += 1
            return ch
        self.i += 1
        depth = 1
        start = self.i
        while self.i < self.n and depth > 0:
            c = self.s[self.i]
            if c == "\\" and self.i + 1 < self.n:
                self.i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    out = self.s[start:self.i]
                    self.i += 1
                    return out
            self.i += 1
        return self.s[start:self.i]

    def _read_bracket_raw(self) -> str | None:
        self._skip_ws()
        if self.i >= self.n or self.s[self.i] != "[":
            return None
        self.i += 1
        depth = 1
        start = self.i
        while self.i < self.n and depth > 0:
            c = self.s[self.i]
            if c == "\\" and self.i + 1 < self.n:
                self.i += 2
                continue
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    out = self.s[start:self.i]
                    self.i += 1
                    return out
            self.i += 1
        return self.s[start:self.i]

    def _read_arg(self) -> MathNode:
        self._skip_ws()
        if self.i >= self.n:
            return MathText("")
        if self.s[self.i] == "{":
            self.i += 1
            node = self.parse_until("}")
            if self.i < self.n and self.s[self.i] == "}":
                self.i += 1
            return node
        atom, _ = self._parse_atom(True)
        return atom if atom is not None else MathText("")

    def _read_scripts(self) -> tuple[MathNode | None, MathNode | None]:
        sub: MathNode | None = None
        sup: MathNode | None = None
        while True:
            save = self.i
            self._skip_ws()
            if self.i < self.n and self.s[self.i] == "_" and sub is None:
                self.i += 1
                sub = self._read_arg()
            elif self.i < self.n and self.s[self.i] == "^" and sup is None:
                self.i += 1
                sup = self._read_arg()
            elif self.i < self.n and self.s[self.i] == "'":
                primes = ""
                while self.i < self.n and self.s[self.i] == "'":
                    primes += "′"
                    self.i += 1
                pnode = MathText(primes)
                sup = pnode if sup is None else MathSeq([sup, pnode])
            else:
                self.i = save
                break
        return sub, sup

    def parse_until(self, stop_char: str | None = None) -> MathNode:
        items: list[MathNode] = []
        expect_operand = True
        while self.i < self.n:
            c = self.s[self.i]
            if stop_char and c == stop_char:
                break
            if c.isspace():
                self.i += 1
                continue
            atom, next_expect = self._parse_atom(expect_operand)
            if atom is None:
                break
            sub, sup = self._read_scripts()
            if sub is not None or sup is not None:
                if isinstance(atom, MathBigOp) and atom.sub is None and atom.sup is None:
                    atom = MathBigOp(atom.symbol, sub, sup, atom.is_text)
                else:
                    atom = MathSubSup(atom, sub, sup)
                    next_expect = False
            items.append(atom)
            expect_operand = next_expect
        if not items:
            return MathText("")
        if len(items) == 1:
            return items[0]
        return MathSeq(items)

    def _parse_environment(self, env: str) -> MathNode:
        # Optional column spec for array, e.g. \begin{array}{cc}
        if env == "array":
            self._read_group_raw()
        end_tag = f"\\end{{{env}}}"
        end_pos = self.s.find(end_tag, self.i)
        if end_pos < 0:
            body = self.s[self.i:]
            self.i = self.n
        else:
            body = self.s[self.i:end_pos]
            self.i = end_pos + len(end_tag)

        # Split rows on \\ (ignoring nested braces)
        raw_rows = _split_top_level(body, "\\\\")
        rows: list[list[MathNode]] = []
        for raw_row in raw_rows:
            if not raw_row.strip():
                continue
            cells = [_Parser(cell).parse_until() for cell in _split_top_level(raw_row, "&")]
            rows.append(cells)
        left, right = MATRIX_DELIMS.get(env, ("", ""))
        return MathMatrix(rows, left, right)

    def _parse_atom(self, expect_operand: bool = True) -> tuple[MathNode | None, bool]:
        if self.i >= self.n:
            return None, expect_operand
        c = self.s[self.i]
        if c == "{":
            self.i += 1
            node = self.parse_until("}")
            if self.i < self.n and self.s[self.i] == "}":
                self.i += 1
            return node, False
        if c == "}":
            return None, expect_operand
        if c == "~":
            self.i += 1
            return MathText(" "), expect_operand
        if c == "\\":
            cmd = self._read_cmd()
            if not cmd:
                return MathText("\\"), False
            if cmd == "\\":
                return MathText("\n"), True
            if cmd == "begin":
                env = self._read_group_raw().strip()
                return self._parse_environment(env), False
            if cmd in ("frac", "dfrac", "tfrac", "cfrac"):
                num = self._read_arg()
                den = self._read_arg()
                return MathFrac(num, den), False
            if cmd in ("binom", "dbinom", "tbinom"):
                top = self._read_arg()
                bot = self._read_arg()
                return MathMatrix([[top], [bot]], "(", ")"), False
            if cmd == "sqrt":
                idx_raw = self._read_bracket_raw()
                rad = self._read_arg()
                idx = _Parser(idx_raw).parse_until() if idx_raw is not None else None
                return MathSqrt(rad, idx), False
            if cmd in ("left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr"):
                self._skip_ws()
                if self.i >= self.n:
                    return MathText(""), expect_operand
                if self.s[self.i] == ".":
                    self.i += 1
                    return MathText(""), expect_operand
                if self.s[self.i] == "\\":
                    dcmd = self._read_cmd()
                    sym = SYMBOLS.get(dcmd, dcmd)
                    return MathText(sym), (cmd in ("left", "bigl", "Bigl"))
                dch = self.s[self.i]
                self.i += 1
                return MathText(dch), (dch in "([{")
            if cmd in ("text", "textrm", "mathrm", "operatorname", "mbox", "hbox"):
                raw = self._read_group_raw()
                return MathText(raw, italic=False), False
            if cmd in ("mathbf", "textbf", "boldsymbol", "bm"):
                raw = self._read_group_raw()
                return MathText(latex_to_unicode(raw), italic=False, bold=True), False
            if cmd in ("mathit", "textit"):
                raw = self._read_group_raw()
                return MathText(latex_to_unicode(raw), italic=True), False
            if cmd in ("texttt", "mathtt"):
                raw = self._read_group_raw()
                return MathText(raw, italic=False, mono=True), False
            if cmd == "mathbb":
                raw = self._read_group_raw()
                return MathText("".join(BLACKBOARD.get(ch, ch) for ch in raw)), False
            if cmd in ("mathcal", "mathscr"):
                raw = self._read_group_raw()
                return MathText("".join(CALLIGRAPHIC.get(ch, ch) for ch in raw)), False
            if cmd in COMBINING_ACCENTS:
                body = self._read_arg()
                return MathAccent(cmd, body), False
            if cmd in ("limits", "nolimits", "displaystyle", "textstyle", "scriptstyle", "nonumber", "notag"):
                return MathText(""), expect_operand
            if cmd in ("color", "textcolor"):
                self._read_group_raw()
                return (self._read_arg(), False) if cmd == "textcolor" else (MathText(""), expect_operand)
            if cmd in BIG_OPS:
                sym, is_text = BIG_OPS[cmd]
                return MathBigOp(sym, None, None, is_text), True
            if cmd in FUNCTIONS:
                return MathText(cmd, italic=False), True
            if cmd in SYMBOLS:
                sym = SYMBOLS[cmd]
                if cmd in SPACED_SYMBOLS:
                    if expect_operand and cmd in ("pm", "mp"):
                        return MathText(sym), True
                    return MathText(f" {sym} "), True
                return MathText(sym), False
            # Unknown command: preserve readable name without backslash
            return MathText(cmd), False

        # Operators: unary +/- stays tight (-b, e^{-x^2}); binary operators get clean spacing
        if c == "-":
            self.i += 1
            return MathText("−" if expect_operand else " − "), True
        if c == "+":
            self.i += 1
            return MathText("+" if expect_operand else " + "), True
        if c in "=<>":
            self.i += 1
            return MathText(f" {c} "), True
        if c in ",;":
            self.i += 1
            return MathText(f"{c} "), True
        if c in "([":
            self.i += 1
            return MathText(c), True
        if c.isalpha():
            self.i += 1
            return MathText(c, italic=True), False
        if c.isdigit():
            start = self.i
            while self.i < self.n and (self.s[self.i].isdigit() or self.s[self.i] == "."):
                self.i += 1
            return MathText(self.s[start:self.i], italic=False), False
        self.i += 1
        return MathText(c), False


def _split_top_level(text: str, sep: str) -> list[str]:
    out: list[str] = []
    depth = 0
    buf: list[str] = []
    i = 0
    n = len(text)
    sl = len(sep)
    while i < n:
        if depth == 0 and text[i:i + sl] == sep:
            out.append("".join(buf))
            buf.clear()
            i += sl
            continue
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}" and depth > 0:
            depth -= 1
        buf.append(c)
        i += 1
    out.append("".join(buf))
    return out


def parse_latex(src: str) -> MathNode:
    return _Parser((src or "").strip()).parse_until()


# --------------------------------------------------------------------------------------------- Plain Unicode
def _to_script_unicode(text: str, table: dict[int, int], prefix: str) -> str:
    t = text.strip()
    if not t:
        return ""
    mapped = t.translate(table)
    if all(ch != orig or ch.isspace() for ch, orig in zip(mapped, t, strict=False)) or len(t) == 1 and mapped != t:
        return mapped
    return f"{prefix}({t})" if len(t) > 1 else f"{prefix}{t}"


def _node_unicode(node: MathNode) -> str:
    if isinstance(node, MathText):
        return node.text
    if isinstance(node, MathSeq):
        return "".join(_node_unicode(x) for x in node.items)
    if isinstance(node, MathSubSup):
        base = _node_unicode(node.base)
        sub = _to_script_unicode(_node_unicode(node.sub), _SUB_MAP, "_") if node.sub is not None else ""
        sup = _to_script_unicode(_node_unicode(node.sup), _SUP_MAP, "^") if node.sup is not None else ""
        return f"{base}{sub}{sup}"
    if isinstance(node, MathFrac):
        num = _node_unicode(node.num).strip()
        den = _node_unicode(node.den).strip()
        n_str = f"({num})" if any(ch in num for ch in " +-−") and len(num) > 2 else num
        d_str = f"({den})" if any(ch in den for ch in " +-−") and len(den) > 2 else den
        return f"{n_str}/{d_str}"
    if isinstance(node, MathSqrt):
        rad = _node_unicode(node.radicand).strip()
        idx = _to_script_unicode(_node_unicode(node.index), _SUP_MAP, "") if node.index is not None else ""
        return f"{idx}√({rad})" if len(rad) > 1 else f"{idx}√{rad}"
    if isinstance(node, MathBigOp):
        sub = _to_script_unicode(_node_unicode(node.sub), _SUB_MAP, "_") if node.sub is not None else ""
        sup = _to_script_unicode(_node_unicode(node.sup), _SUP_MAP, "^") if node.sup is not None else ""
        return f"{node.symbol}{sub}{sup} "
    if isinstance(node, MathAccent):
        body = _node_unicode(node.body).strip()
        comb = COMBINING_ACCENTS.get(node.kind, "")
        if len(body) == 1 and comb:
            return body + comb
        return "".join(ch + comb if not ch.isspace() else ch for ch in body) if comb else body
    if isinstance(node, MathMatrix):
        row_strs = [", ".join(_node_unicode(c).strip() for c in r) for r in node.rows]
        return f"{node.left}{'; '.join(row_strs)}{node.right}"
    return ""


def latex_to_unicode(src: str) -> str:
    """Convert LaTeX math to clean readable Unicode text."""
    return " ".join(_node_unicode(parse_latex(src)).split())


# --------------------------------------------------------------------------------------------- Pango Markup
def _node_pango(node: MathNode) -> str:
    if isinstance(node, MathText):
        esc = html.escape(node.text)
        if not esc:
            return ""
        if node.mono:
            return f"<tt>{esc}</tt>"
        if node.bold and node.italic:
            return f"<b><i>{esc}</i></b>"
        if node.bold:
            return f"<b>{esc}</b>"
        if node.italic:
            return f"<i>{esc}</i>"
        return esc
    if isinstance(node, MathSeq):
        return "".join(_node_pango(x) for x in node.items)
    if isinstance(node, MathSubSup):
        base = _node_pango(node.base)
        sub = f"<sub>{_node_pango(node.sub)}</sub>" if node.sub is not None else ""
        sup = f"<sup>{_node_pango(node.sup)}</sup>" if node.sup is not None else ""
        return f"{base}{sub}{sup}"
    if isinstance(node, MathFrac):
        num = _node_pango(node.num).strip()
        den = _node_pango(node.den).strip()
        num_plain = _node_unicode(node.num).strip()
        den_plain = _node_unicode(node.den).strip()
        n_str = f"({num})" if any(ch in num_plain for ch in " +-−") and len(num_plain) > 2 else num
        d_str = f"({den})" if any(ch in den_plain for ch in " +-−") and len(den_plain) > 2 else den
        return f"{n_str}/{d_str}"
    if isinstance(node, MathSqrt):
        rad = _node_pango(node.radicand).strip()
        rad_plain = _node_unicode(node.radicand).strip()
        idx = f"<sup>{_node_pango(node.index)}</sup>" if node.index is not None else ""
        return f"{idx}√({rad})" if len(rad_plain) > 1 else f"{idx}√{rad}"
    if isinstance(node, MathBigOp):
        sym = html.escape(node.symbol)
        sub = f"<sub>{_node_pango(node.sub)}</sub>" if node.sub is not None else ""
        sup = f"<sup>{_node_pango(node.sup)}</sup>" if node.sup is not None else ""
        return f"{sym}{sub}{sup} "
    if isinstance(node, MathAccent):
        if node.kind == "underline":
            return f"<u>{_node_pango(node.body)}</u>"
        if node.kind == "overline":
            return f"<span overline='single'>{_node_pango(node.body)}</span>"
        body = _node_unicode(node.body).strip()
        comb = COMBINING_ACCENTS.get(node.kind, "")
        txt = (body + comb) if (len(body) == 1 and comb) else (
            "".join(ch + comb if not ch.isspace() else ch for ch in body) if comb else body
        )
        esc = html.escape(txt)
        return f"<i>{esc}</i>" if (isinstance(node.body, MathText) and node.body.italic) else esc
    if isinstance(node, MathMatrix):
        row_strs = [", ".join(_node_pango(c).strip() for c in r) for r in node.rows]
        return f"{html.escape(node.left)}{'; '.join(row_strs)}{html.escape(node.right)}"
    return ""


def latex_to_pango(src: str) -> str:
    """Convert inline LaTeX math to Pango markup (with serif math face and real sup/sub)."""
    inner = _node_pango(parse_latex(src)).strip()
    return f"<span font_family='serif'>{inner}</span>"
