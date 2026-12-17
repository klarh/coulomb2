"""TeX math to MathML, at build time (design C.H.5).

Browsers draw MathML themselves, so a page with math needs no script and no
fonts, and the Content-Security-Policy stays as it is. This is a small,
pure-Python subset of TeX math (no dependencies: it runs wherever a site is
built, the browser's Pyodide included):

    letters, digits, operators       x + 2y = 3,  a \\le b
    ^ and _ (with {groups})          x^2, a_{ij}, e^{i\\pi}
    \\frac{a}{b}  \\sqrt{x}  \\sqrt[n]{x}  \\binom{n}{k}
    Greek letters and the usual symbols (\\alpha, \\sum, \\int, \\infty, \\to, ...)
    \\sum \\prod \\int \\lim with limits, \\sin \\log ... as function names
    \\left( ... \\right)  \\hat \\bar \\vec \\tilde \\dot \\overline \\underline
    \\text{...} \\mathrm \\mathbf \\mathit \\mathbb \\mathcal
    \\begin{matrix|pmatrix|bmatrix|vmatrix|cases|aligned} ... & ... \\\\ ... \\end{...}

What isn't understood shows as its own source, in red (`<merror>`), never
dropped. The output is built from escaped text only, like microblog.text.
"""

from __future__ import annotations

import html
import re

MATH_MAX = 2000  # characters of TeX in one formula
DEPTH_MAX = 32

GREEK = {n: c for n, c in zip(
    "alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu nu xi pi varpi rho "
    "varrho sigma varsigma tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon "
    "Phi Psi Omega".split(),
    "αβγδϵεζηθϑικλμνξπϖρϱσςτυϕφχψωΓΔΘΛΞΠΣΥΦΨΩ")}
OPS = {
    "pm": "±", "mp": "∓", "times": "×", "div": "÷", "cdot": "⋅", "ast": "∗", "star": "⋆", "circ": "∘",
    "bullet": "∙", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠", "approx": "≈",
    "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝", "ll": "≪", "gg": "≫",
    "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "supset": "⊃", "subseteq": "⊆", "supseteq": "⊇",
    "cup": "∪", "cap": "∩", "setminus": "∖", "wedge": "∧", "land": "∧", "vee": "∨", "lor": "∨", "neg": "¬",
    "lnot": "¬", "oplus": "⊕", "otimes": "⊗", "to": "→", "rightarrow": "→", "leftarrow": "←",
    "gets": "←", "leftrightarrow": "↔", "Rightarrow": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔",
    "implies": "⟹", "iff": "⟺", "mapsto": "↦", "uparrow": "↑", "downarrow": "↓", "forall": "∀",
    "exists": "∃", "partial": "∂", "nabla": "∇", "mid": "∣", "parallel": "∥", "perp": "⊥",
    "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉",
    "ldots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱", "dots": "…", "colon": ":",
    "lbrace": "{", "rbrace": "}", "{": "{", "}": "}", "|": "‖", "vert": "|", "Vert": "‖",
}
IDENTS = {"infty": "∞", "emptyset": "∅", "varnothing": "∅", "hbar": "ℏ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ",
          "aleph": "ℵ", "prime": "′", "angle": "∠", "triangle": "△", "degree": "°"}
BIG = {"sum": "∑", "prod": "∏", "coprod": "∐", "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
       "bigcup": "⋃", "bigcap": "⋂", "bigoplus": "⨁", "bigotimes": "⨂"}
FUNCS = set("sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln exp det dim ker gcd deg arg "
            "max min sup inf lim liminf limsup Pr hom".split())
LIMITS = {"lim", "liminf", "limsup", "max", "min", "sup", "inf", "det", "gcd", "Pr"}
ACCENTS = {"hat": "^", "widehat": "^", "bar": "¯", "overline": "¯", "vec": "→", "tilde": "~", "widetilde": "~",
           "dot": "˙", "ddot": "¨", "check": "ˇ", "breve": "˘", "acute": "´", "grave": "`"}
VARIANTS = {"mathbf": "bold", "boldsymbol": "bold-italic", "mathit": "italic", "mathrm": "normal",
            "mathbb": "double-struck", "mathcal": "script", "mathscr": "script", "mathfrak": "fraktur",
            "mathsf": "sans-serif", "mathtt": "monospace", "operatorname": "normal"}
SPACES = {",": "0.1667em", ":": "0.2222em", ";": "0.2778em", "!": "-0.1667em", "quad": "1em", "qquad": "2em",
          " ": "0.25em"}
ENVS = {"matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
        "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "cases": ("{", ""), "aligned": ("", ""),
        "align": ("", ""), "align*": ("", ""), "gathered": ("", ""), "array": ("", "")}
_TOKEN = re.compile(r"\\([A-Za-z]+\*?|.)|(\s+)|(\d+(?:\.\d+)?)|(.)", re.S)


def esc(s) -> str:
    return html.escape(str(s), quote=True)


class _Fail(Exception):
    pass


def to_mathml(tex: str, display: bool = False) -> str:
    """One formula as a <math> element (`display`: a block of its own). Never raises."""
    src = str(tex)
    attr = ' display="block"' if display else ""
    alt = f' alttext="{esc(src[:MATH_MAX])}"'
    if len(src) > MATH_MAX:
        return f"<math{attr}{alt}><merror><mtext>{esc(src[:200])}…</mtext></merror></math>"
    try:
        body = _Parser(src).run()
    except (_Fail, RecursionError, IndexError):
        body = f"<merror><mtext>{esc(src)}</mtext></merror>"
    return f"<math{attr}{alt}><mrow>{body}</mrow></math>"


class _Parser:
    def __init__(self, src: str):
        self.toks = [(m.group(1), m.group(2), m.group(3), m.group(4)) for m in _TOKEN.finditer(src)]
        self.i = 0
        self.depth = 0

    def run(self) -> str:
        out = self.seq(stop=())
        if self.i < len(self.toks):
            raise _Fail
        return out

    # --- tokens ---------------------------------------------------------------------------

    def peek(self):
        while self.i < len(self.toks) and self.toks[self.i][1] is not None:
            self.i += 1
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self):
        t = self.peek()
        if t is None:
            raise _Fail
        self.i += 1
        return t

    def is_cmd(self, t, *names) -> bool:
        return t is not None and t[0] in names

    def is_char(self, t, *chars) -> bool:
        return t is not None and t[3] in chars

    # --- structure ------------------------------------------------------------------------

    def seq(self, stop) -> str:
        """Atoms until a token in `stop` (not taken), or the end."""
        self.depth += 1
        if self.depth > DEPTH_MAX:
            raise _Fail
        out = []
        while True:
            t = self.peek()
            if t is None or (t[3] is not None and t[3] in stop) or (t[0] is not None and t[0] in stop):
                break
            out.append(self.scripted())
        self.depth -= 1
        return "".join(out)

    def group(self) -> str:
        """A {group} or one atom (an argument)."""
        t = self.peek()
        if self.is_char(t, "{"):
            self.take()
            inner = self.seq(stop=("}",))
            if not self.is_char(self.take(), "}"):
                raise _Fail
            return f"<mrow>{inner}</mrow>"
        if t is not None and t[2] is not None and len(t[2]) > 1:  # (\frac12: one digit an argument)
            self.toks[self.i] = (None, None, t[2][1:], None)
            return f"<mn>{esc(t[2][0])}</mn>"
        return self.atom()

    def raw_group(self) -> str:
        """A {group}'s text as written (\\text, environment names)."""
        if not self.is_char(self.take(), "{"):
            raise _Fail
        out, depth = [], 1
        while True:
            if self.i >= len(self.toks):
                raise _Fail
            c, sp, num, ch = self.toks[self.i]
            self.i += 1
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return "".join(out)
            out.append(sp or num or ch or ("\\" + c if c not in ("{", "}") else c))

    def scripted(self) -> str:
        """An atom with its ^ and _ (as limits under and over a big operator)."""
        t = self.peek()
        base_big = t is not None and t[0] in BIG or (t is not None and t[0] in LIMITS)
        base = self.atom()
        sub = sup = None
        while True:
            t = self.peek()
            if self.is_char(t, "_") and sub is None:
                self.take()
                sub = self.group()
            elif self.is_char(t, "^") and sup is None:
                self.take()
                sup = self.group()
            elif self.is_char(t, "'"):
                self.take()
                sup = (sup or "") + "<mo>′</mo>"
            else:
                break
        if sub is None and sup is None:
            return base
        if base_big:
            if sub is not None and sup is not None:
                return f"<munderover>{base}{sub}{sup}</munderover>"
            return f"<munder>{base}{sub}</munder>" if sub is not None else f"<mover>{base}{sup}</mover>"
        if sub is not None and sup is not None:
            return f"<msubsup>{base}{sub}{sup}</msubsup>"
        return f"<msub>{base}{sub}</msub>" if sub is not None else f"<msup>{base}<mrow>{sup}</mrow></msup>"

    def atom(self) -> str:
        cmd, _sp, num, ch = self.take()
        if num is not None:
            return f"<mn>{esc(num)}</mn>"
        if ch is not None:
            if ch == "{":
                inner = self.seq(stop=("}",))
                if not self.is_char(self.take(), "}"):
                    raise _Fail
                return f"<mrow>{inner}</mrow>"
            if ch in "}&^_":
                raise _Fail
            if ch == "~":
                return '<mspace width="0.25em"/>'
            if ch.isalpha():
                return f"<mi>{esc(ch)}</mi>"
            return f"<mo>{esc(ch)}</mo>"
        return self.command(cmd)

    def command(self, c: str) -> str:
        if c in GREEK:
            return f"<mi>{GREEK[c]}</mi>"
        if c in IDENTS:
            return f"<mi>{IDENTS[c]}</mi>"
        if c in OPS:
            return f"<mo>{esc(OPS[c])}</mo>"
        if c in BIG:
            return f'<mo largeop="true" movablelimits="true">{BIG[c]}</mo>'
        if c in FUNCS:
            return f"<mi>{c}</mi>" if c not in LIMITS else f'<mo movablelimits="true">{c}</mo>'
        if c in SPACES:
            return f'<mspace width="{SPACES[c]}"/>'
        if c == "\\":
            return '<mspace linebreak="newline"/>'
        if c in ("frac", "dfrac", "tfrac", "binom"):
            a, b = self.group(), self.group()
            frac = f"<mfrac>{a}{b}</mfrac>" if c != "binom" else f'<mfrac linethickness="0">{a}{b}</mfrac>'
            return f"<mrow><mo>(</mo>{frac}<mo>)</mo></mrow>" if c == "binom" else frac
        if c == "sqrt":
            if self.is_char(self.peek(), "["):
                self.take()
                n = self.seq(stop=("]",))
                self.take()
                return f"<mroot>{self.group()}<mrow>{n}</mrow></mroot>"
            return f"<msqrt>{self.group()}</msqrt>"
        if c in ACCENTS:
            return f'<mover accent="true">{self.group()}<mo>{esc(ACCENTS[c])}</mo></mover>'
        if c == "underline":
            return f'<munder accentunder="true">{self.group()}<mo>_</mo></munder>'
        if c in VARIANTS:
            if c == "operatorname":
                return f"<mi>{esc(self.raw_group())}</mi>"
            return f'<mstyle mathvariant="{VARIANTS[c]}">{self.group()}</mstyle>'
        if c in ("text", "textrm", "mbox", "textit", "textbf"):
            return f"<mtext>{esc(self.raw_group())}</mtext>"
        if c == "left":
            open_ = self.fence()
            inner = self.seq(stop=("right",))
            self.take()
            close = self.fence()
            return f'<mrow><mo stretchy="true">{esc(open_)}</mo>{inner}<mo stretchy="true">{esc(close)}</mo></mrow>'
        if c in ("big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr"):
            return f"<mo>{esc(self.fence())}</mo>"
        if c == "begin":
            return self.env(self.raw_group())
        raise _Fail

    def fence(self) -> str:
        cmd, _sp, _num, ch = self.take()
        if ch is not None:
            return "" if ch == "." else ch
        if cmd in OPS:
            return OPS[cmd]
        raise _Fail

    def env(self, name: str) -> str:
        if name not in ENVS:
            raise _Fail
        if name == "array" and self.is_char(self.peek(), "{"):
            self.raw_group()  # (column spec: ignored)
        rows, row = [], []
        while True:
            cell = self.seq(stop=("&", "\\", "end"))
            row.append(f"<mtd>{cell}</mtd>")
            t = self.take()
            if self.is_char(t, "&"):
                continue
            rows.append(f"<mtr>{''.join(row)}</mtr>")
            row = []
            if self.is_cmd(t, "\\"):
                if self.is_cmd(self.peek(), "end"):
                    self.take()
                    break
                continue
            break  # \end
        if self.raw_group() != name:
            raise _Fail
        align = ' columnalign="right left"' if name.startswith(("align", "aligned")) else \
            ' columnalign="left left"' if name == "cases" else ""
        table = f"<mtable{align}>{''.join(rows)}</mtable>"
        lo, hi = ENVS[name]
        if lo or hi:
            return f"<mrow><mo>{esc(lo)}</mo>{table}<mo>{esc(hi)}</mo></mrow>"
        return table
