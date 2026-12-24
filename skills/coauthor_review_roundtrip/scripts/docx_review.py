"""共著者から届いた docx に、本文を変えずにコメントと提案を足すための部品と CLI。

サブコマンド:
  add       コメント一覧 (JSON) を docx に入れる
  transfer  確認用の写しに付いたコメントと提案を、相手の元ファイルへ移す
  compare   返した版と、戻ってきた改訂版を比べる

標準ライブラリのみ。元の docx は上書きしない。使い方は ../SKILL.md を参照。
"""
from __future__ import annotations

import argparse
import collections
import difflib
import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.dom import minidom

NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
NS_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
NS_XMLNS = "http://www.w3.org/2000/xmlns/"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"
REL_EX = "http://schemas.microsoft.com/office/2011/relationships/commentsExtended"
CT = "application/vnd.openxmlformats-officedocument.wordprocessingml."
DOC = "word/document.xml"
RELS = "word/_rels/document.xml.rels"
SINGLE = {"tab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "-"}


class ReviewError(Exception):
    pass


def is_w(node, *names):
    return (node.nodeType == node.ELEMENT_NODE and node.namespaceURI == NS_W
            and (not names or node.localName in names))


def wget(el, name):
    return el.getAttributeNS(NS_W, name)


def norm(text):
    """照合用の正規化。文字数を変えない置き換えだけを行う (位置がずれないように)。"""
    table = {"\u00a0": " ", "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
             "\u2011": "-", "\u000b": "\n"}
    return "".join(table.get(c, c) for c in text)


# ---------------------------------------------------------------- 読み込み

@dataclass
class Unit:
    """本文の 1 文字。run の中のどの要素の何文字目か、どの変更履歴の中かを持つ。"""
    char: str
    run: object
    node: object
    index: int
    change: tuple | None   # (kind, author, 要素)
    in_field: bool


@dataclass
class Para:
    element: object
    units: list = field(default_factory=list)
    marks: list = field(default_factory=list)   # (位置, "start"/"end", コメント ID)

    def text(self, keep=lambda u: True):
        return "".join(u.char for u in self.units if keep(u))


class Docx:
    def __init__(self, path):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            self.infos = z.infolist()
            self.parts = {i.filename: z.read(i) for i in self.infos}
        if DOC not in self.parts:
            raise ReviewError(f"Word の docx ではありません: {path}")
        self.doc = self.parse(DOC)
        self.comments_part = self._related(REL, "word/comments.xml")
        self.ex_part = self._related(REL_EX, "word/commentsExtended.xml")
        self.paras = self._read_paras()
        self.comments = self._read_comments()

    def parse(self, name):
        data = self.parts[name]
        if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data:
            raise ReviewError(f"DTD を含む XML は読みません: {name}")
        return minidom.parseString(data)

    def _related(self, rel_type, default):
        if RELS in self.parts:
            for r in self.parse(RELS).documentElement.childNodes:
                if r.nodeType == r.ELEMENT_NODE and r.getAttribute("Type") == rel_type:
                    target = r.getAttribute("Target")
                    return target.lstrip("/") if target.startswith("/") else "word/" + target
        return default

    def _read_paras(self):
        paras = []
        depth = [0]   # 複合フィールドの入れ子。段落をまたぐことがある

        def walk(node, para, run, change, simple):
            for c in list(node.childNodes):
                if c.nodeType != c.ELEMENT_NODE:
                    continue
                if c.localName == "Fallback":     # AlternateContent の重複側
                    continue
                if is_w(c, "p"):
                    p = Para(c)
                    paras.append(p)
                    walk(c, p, None, None, False)
                elif is_w(c, "pPr", "rPr", "moveFromRangeStart", "moveToRangeStart"):
                    continue
                elif is_w(c, "ins", "del", "moveFrom", "moveTo") and para:
                    kind = "ins" if c.localName in ("ins", "moveTo") else "del"
                    walk(c, para, run, (kind, wget(c, "author"), c), simple)
                elif is_w(c, "commentRangeStart", "commentRangeEnd") and para:
                    side = "start" if c.localName.endswith("Start") else "end"
                    para.marks.append((len(para.units), side, wget(c, "id")))
                elif is_w(c, "fldSimple"):
                    walk(c, para, run, change, True)
                elif is_w(c, "r"):
                    walk(c, para, c, change, simple)
                elif is_w(c, "fldChar"):
                    kind = wget(c, "fldCharType")
                    depth[0] += (kind == "begin") - (kind == "end")
                    depth[0] = max(depth[0], 0)
                elif run is not None and para and is_w(c, "t", "delText"):
                    data = "".join(t.data for t in c.childNodes if t.nodeType == t.TEXT_NODE)
                    for i, ch in enumerate(data):
                        para.units.append(Unit(ch, run, c, i, change, simple or depth[0] > 0))
                elif run is not None and para and is_w(c, *SINGLE):
                    para.units.append(Unit(SINGLE[c.localName], run, c, 0, change,
                                           simple or depth[0] > 0))
                else:
                    walk(c, para, run, change, simple)

        walk(self.doc.documentElement, None, None, None, False)
        return paras

    def _read_comments(self):
        out = collections.OrderedDict()
        if self.comments_part not in self.parts:
            return out
        parents = {}
        if self.ex_part in self.parts:
            for e in self.parse(self.ex_part).documentElement.childNodes:
                if e.nodeType == e.ELEMENT_NODE and e.localName == "commentEx":
                    parents[e.getAttributeNS(NS_W15, "paraId")] = (
                        e.getAttributeNS(NS_W15, "paraIdParent"),
                        e.getAttributeNS(NS_W15, "done") == "1")
        by_para = {}
        for c in self.parse(self.comments_part).documentElement.childNodes:
            if not is_w(c, "comment"):
                continue
            ps = c.getElementsByTagNameNS(NS_W, "p")
            text = "\n".join("".join(
                "".join(x.data for x in t.childNodes if x.nodeType == x.TEXT_NODE)
                if t.localName == "t" else SINGLE[t.localName]
                for t in p.getElementsByTagNameNS(NS_W, "*") if t.localName in ("t", *SINGLE))
                for p in ps)
            pid = ps[-1].getAttributeNS(NS_W14, "paraId") if ps else ""
            cid = wget(c, "id")
            by_para[pid] = cid
            out[cid] = {"id": cid, "author": wget(c, "author"), "date": wget(c, "date"),
                        "text": text, "para_id": pid, "parent": None, "done": False}
        for c in out.values():
            parent, done = parents.get(c["para_id"], ("", False))
            c["parent"] = by_para.get(parent) if parent else None
            c["done"] = done
        for pi, p in enumerate(self.paras):
            for pos, side, cid in p.marks:
                if cid in out:
                    out[cid][side] = (pi, pos)
        return out

    def anchor(self, c):
        """コメントが付いている文字列 (他人の変更履歴の削除分も含む)。"""
        if "start" not in c or "end" not in c:
            return ""
        (a, i), (b, j) = c["start"], c["end"]
        if a == b:
            return "".join(u.char for u in self.paras[a].units[i:j])
        texts = [self.paras[a].text()[i:]] + [p.text() for p in self.paras[a + 1:b]]
        return "\n".join(texts + [self.paras[b].text()[:j]])


# ---------------------------------------------------------------- 書き込み

@dataclass
class Item:
    """docx に入れる 1 件。位置は元ファイルの (段落番号, 文字位置)。"""
    start: tuple
    end: tuple
    author: str
    date: str
    comment: str | None = None
    edit: str | None = None      # 提案の新しい文字列 ("" は削除だけ)
    parent: str | None = None    # 返信先 (元ファイルのコメント ID、または先に入れた key)
    key: str | None = None


class Writer:
    def __init__(self, src: Docx):
        self.d = src
        self.ids = [int(c) for c in src.comments if c.lstrip("-").isdigit()]
        for el in src.doc.getElementsByTagNameNS(NS_W, "*"):
            v = wget(el, "id")
            if v.lstrip("-").isdigit():
                self.ids.append(int(v))
        self.next_id = max(self.ids, default=0) + 1
        self.para_ids = set(re.findall(rb'paraId="([0-9A-Fa-f]{8})"',
                                       b"".join(v for k, v in src.parts.items()
                                                if k.endswith(".xml"))))
        self.new_comments, self.key_para = [], {}
        self.prefix = src.doc.documentElement.prefix or "w"

    def _id(self):
        self.next_id += 1
        return str(self.next_id - 1)

    def _para_id(self):
        n = 0x10000000
        while f"{n:08X}".encode() in self.para_ids:
            n += 1
        self.para_ids.add(f"{n:08X}".encode())
        return f"{n:08X}"

    def el(self, name, doc=None, **attrs):
        e = (doc or self.d.doc).createElementNS(NS_W, f"{self.prefix}:{name}")
        for k, v in attrs.items():
            e.setAttributeNS(NS_W, f"{self.prefix}:{k}", v)
        return e

    def _split(self, para, pos):
        """pos の直前で run を切り、pos 以降の先頭の run を返す。段落末尾なら None。"""
        units = para.units
        if pos >= len(units):
            return None
        u = units[pos]
        if pos and units[pos - 1].run is u.run:
            old, new = u.run, u.run.cloneNode(False)
            for c in old.childNodes:
                if is_w(c, "rPr"):
                    new.appendChild(c.cloneNode(True))
            node = u.node
            if u.index:
                data = "".join(t.data for t in node.childNodes)
                tail = node.cloneNode(False)
                tail.appendChild(self.d.doc.createTextNode(data[u.index:]))
                while node.firstChild:
                    node.removeChild(node.firstChild)
                node.appendChild(self.d.doc.createTextNode(data[:u.index]))
                for n in (node, tail):
                    n.setAttribute("xml:space", "preserve")
                old.insertBefore(tail, node.nextSibling)
                shift = u.index
                for x in units[pos:]:
                    if x.node is not node:
                        break
                    x.node, x.index = tail, x.index - shift
                node = tail
            cur = node
            while cur is not None:
                nxt = cur.nextSibling
                new.appendChild(cur)
                cur = nxt
            old.parentNode.insertBefore(new, old.nextSibling)
            for x in units[pos:]:
                if x.run is not old:
                    break
                x.run = new
        return units[pos].run

    def _place(self, para, pos, node, after_prev):
        """pos に node を置く。after_prev なら直前の文字の run のすぐ後ろに置く。"""
        run = self._split(para, pos)
        if after_prev and pos > 0:
            prev = para.units[pos - 1].run
            prev.parentNode.insertBefore(node, prev.nextSibling)
        elif run is not None:
            run.parentNode.insertBefore(node, run)
        else:
            para.element.appendChild(node)
        return node

    def blocked(self, item):
        """提案にできない範囲 (他人の変更履歴・引用フィールドの中) なら理由を返す。"""
        if item.start[0] != item.end[0]:
            return "段落をまたぐ"
        units = self.d.paras[item.start[0]].units
        i, j = item.start[1], item.end[1]
        near = units[i:j] if j > i else units[max(i - 1, 0):i + 1]
        if any(u.in_field for u in near) and (j > i or all(u.in_field for u in near)):
            return "引用などのフィールドの中"
        if any(u.change for u in near) and (j > i or all(u.change for u in near)):
            return "既存の変更履歴の中"
        return ""

    def _edit(self, item):
        para = self.d.paras[item.start[0]]
        i, j = item.start[1], item.end[1]
        attrs = {"author": item.author, "date": item.date}
        self._split(para, j)
        self._split(para, i)
        last = None
        runs = []
        for u in para.units[i:j]:
            if not runs or runs[-1] is not u.run:
                runs.append(u.run)
        for r in runs:
            d = self.el("del", id=self._id(), **attrs)
            r.parentNode.insertBefore(d, r)
            d.appendChild(r)
            for t in list(r.childNodes):
                if is_w(t, "t"):
                    dt = self.el("delText")
                    dt.setAttribute("xml:space", "preserve")
                    for x in list(t.childNodes):
                        dt.appendChild(x)
                    r.replaceChild(dt, t)
                    for u in para.units:
                        if u.node is t:
                            u.node = dt
            last = d
        if item.edit:
            ins = self.el("ins", id=self._id(), **attrs)
            r = self.el("r")
            like = runs[0] if runs else (para.units[i - 1].run if i else
                                        para.units[0].run if para.units else None)
            if like is not None:
                for c in like.childNodes:
                    if is_w(c, "rPr"):
                        r.appendChild(c.cloneNode(True))
            t = self.el("t")
            t.setAttribute("xml:space", "preserve")
            t.appendChild(self.d.doc.createTextNode(item.edit))
            r.appendChild(t)
            ins.appendChild(r)
            if last is not None:
                last.parentNode.insertBefore(ins, last.nextSibling)
            else:
                host = self._place(para, i, ins, after_prev=i > 0)
                up = host.parentNode      # 他人の ins の端に重ねないよう外へ出す
                if is_w(up, "ins", "del", "moveFrom", "moveTo"):
                    up.parentNode.insertBefore(host, up.nextSibling)

    def _comment(self, item):
        cid, pid = self._id(), self._para_id()
        sp, ep = self.d.paras[item.start[0]], self.d.paras[item.end[0]]
        self._place(ep, item.end[1], self.el("commentRangeEnd", id=cid), after_prev=True)
        end = [m for m in ep.element.getElementsByTagNameNS(NS_W, "commentRangeEnd")
               if wget(m, "id") == cid][0]
        ref = self.el("r")
        ref.appendChild(self.el("commentReference", id=cid))
        # 変更履歴の中に参照の run を置くと、提案を却下したときに一緒に消える
        host = end
        while is_w(host.parentNode, "ins", "del", "moveFrom", "moveTo"):
            host = host.parentNode
        host.parentNode.insertBefore(ref, host.nextSibling)
        self._place(sp, item.start[1], self.el("commentRangeStart", id=cid), after_prev=False)
        self.new_comments.append((cid, pid, item))
        if item.key:
            self.key_para[item.key] = pid

    def apply(self, items):
        """コメントを先に、提案を後に入れる。提案は後ろの位置から入れる。"""
        for it in items:
            if it.comment is not None:
                self._comment(it)
        for it in sorted((x for x in items if x.edit is not None),
                         key=lambda x: (x.start, x.end), reverse=True):
            self._edit(it)

    def save(self, out):
        d, parts = self.d, dict(self.d.parts)
        parts[DOC] = d.doc.toxml(encoding="UTF-8", standalone=True)
        if self.new_comments:
            created = d.comments_part not in parts
            cdoc = (minidom.parseString(
                f'<w:comments xmlns:w="{NS_W}" xmlns:w14="{NS_W14}"/>'.encode())
                if created else d.parse(d.comments_part))
            root = cdoc.documentElement
            for pre, uri in (("w", NS_W), ("w14", NS_W14)):
                if not root.hasAttribute(f"xmlns:{pre}"):
                    root.setAttributeNS(NS_XMLNS, f"xmlns:{pre}", uri)
            self._add_ignorable(root, "w14")
            old_para = self._ensure_para_ids(root)
            for cid, pid, it in self.new_comments:
                c = cdoc.createElementNS(NS_W, "w:comment")
                initials = "".join(w[0] for w in it.author.split())[:4] or "R"
                for k, v in (("id", cid), ("author", it.author), ("date", it.date),
                             ("initials", initials)):
                    c.setAttributeNS(NS_W, f"w:{k}", v)
                lines = it.comment.split("\n")
                for n, line in enumerate(lines):
                    p = cdoc.createElementNS(NS_W, "w:p")
                    if n == len(lines) - 1:
                        p.setAttributeNS(NS_W14, "w14:paraId", pid)
                    r = cdoc.createElementNS(NS_W, "w:r")
                    t = cdoc.createElementNS(NS_W, "w:t")
                    t.setAttribute("xml:space", "preserve")
                    t.appendChild(cdoc.createTextNode(line))
                    r.appendChild(t)
                    p.appendChild(r)
                    c.appendChild(p)
                root.appendChild(c)
            parts[d.comments_part] = cdoc.toxml(encoding="UTF-8", standalone=True)
            if created:
                self._register(parts, d.comments_part, REL, CT + "comments+xml")
            self._save_threads(parts, old_para)
        names = [i.filename for i in d.infos]
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for i in d.infos:
                z.writestr(i, parts[i.filename], compress_type=i.compress_type)
            for n in parts:
                if n not in names:
                    z.writestr(n, parts[n])

    @staticmethod
    def _add_ignorable(root, prefix):
        mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
        if not root.hasAttribute("xmlns:mc"):
            root.setAttributeNS(NS_XMLNS, "xmlns:mc", mc)
        now = root.getAttributeNS(mc, "Ignorable").split()
        if prefix not in now:
            root.setAttributeNS(mc, "mc:Ignorable", " ".join(now + [prefix]))

    def _ensure_para_ids(self, root):
        """返信先になる既存コメントに paraId が無ければ振る。{コメント ID: paraId}"""
        wanted = {it.parent for _, _, it in self.new_comments if it.parent}
        out = {}
        for c in root.childNodes:
            if is_w(c, "comment"):
                ps = c.getElementsByTagNameNS(NS_W, "p")
                pid = ps[-1].getAttributeNS(NS_W14, "paraId") if ps else ""
                if not pid and ps and wget(c, "id") in wanted:
                    pid = self._para_id()
                    ps[-1].setAttributeNS(NS_W14, "w14:paraId", pid)
                out[wget(c, "id")] = pid
        return out

    def _save_threads(self, parts, old_para):
        replies = [(pid, self.key_para.get(it.parent) or old_para.get(it.parent))
                   for _, pid, it in self.new_comments if it.parent]
        replies = [(a, b) for a, b in replies if b]
        part = self.d.ex_part
        if part not in parts and not replies:
            return
        created = part not in parts
        xdoc = (minidom.parseString(f'<w15:commentsEx xmlns:w15="{NS_W15}"/>'.encode())
                if created else self.d.parse(part))
        root = xdoc.documentElement
        if not root.hasAttribute("xmlns:w15"):
            root.setAttributeNS(NS_XMLNS, "xmlns:w15", NS_W15)
        have = {e.getAttributeNS(NS_W15, "paraId") for e in root.childNodes
                if e.nodeType == e.ELEMENT_NODE}
        rows = collections.OrderedDict()
        for _, parent in replies:
            if parent not in have:
                rows[parent] = None
        link = dict(replies)
        for _, pid, _ in self.new_comments:
            rows[pid] = link.get(pid)
        for pid, parent in rows.items():
            e = xdoc.createElementNS(NS_W15, "w15:commentEx")
            e.setAttributeNS(NS_W15, "w15:paraId", pid)
            if parent:
                e.setAttributeNS(NS_W15, "w15:paraIdParent", parent)
            e.setAttributeNS(NS_W15, "w15:done", "0")
            root.appendChild(e)
        parts[part] = xdoc.toxml(encoding="UTF-8", standalone=True)
        if created:
            self._register(parts, part, REL_EX, CT + "commentsExtended+xml")

    @staticmethod
    def _register(parts, name, rel_type, content_type):
        rd = minidom.parseString(parts[RELS] if RELS in parts else (
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'))
        root = rd.documentElement
        used = {r.getAttribute("Id") for r in root.childNodes if r.nodeType == r.ELEMENT_NODE}
        n = 1
        while f"rIdRev{n}" in used:
            n += 1
        r = rd.createElementNS(root.namespaceURI, "Relationship")
        for k, v in (("Id", f"rIdRev{n}"), ("Type", rel_type),
                     ("Target", name.removeprefix("word/"))):
            r.setAttribute(k, v)
        root.appendChild(r)
        parts[RELS] = rd.toxml(encoding="UTF-8", standalone=True)
        cd = minidom.parseString(parts["[Content_Types].xml"])
        root = cd.documentElement
        if not any(o.nodeType == o.ELEMENT_NODE and o.getAttribute("PartName") == "/" + name
                   for o in root.childNodes):
            o = cd.createElementNS(root.namespaceURI, "Override")
            o.setAttribute("PartName", "/" + name)
            o.setAttribute("ContentType", content_type)
            root.appendChild(o)
            parts["[Content_Types].xml"] = cd.toxml(encoding="UTF-8", standalone=True)


def write(src: Docx, items, out):
    """items を入れて保存し、元の内容が変わっていないことを確かめる。"""
    out = Path(out)
    if out.resolve() == src.path.resolve():
        raise ReviewError("元ファイルには上書きしません。別の出力名を指定してください")
    before = Docx(src.path)
    w = Writer(src)
    ready, downgraded = [], []
    for it in items:
        why = w.blocked(it) if it.edit is not None else ""
        if why:
            old = "".join(u.char for u in src.paras[it.start[0]].units[it.start[1]:it.end[1]]) \
                if it.start[0] == it.end[0] else ""
            body = f"差し替え案: {it.edit}" if it.edit else "削除案"
            note = body if it.comment is None else f"{it.comment}\n{body}"
            it = Item(it.start, it.end, it.author, it.date, note, None, it.parent, it.key)
            downgraded.append((old, why))
        ready.append(it)
    # 同じ範囲に重なる提案は 1 件目だけを提案にし、残りはコメントに落とす
    taken = []
    for n, it in enumerate(ready):
        if it.edit is None:
            continue
        p, i, j = it.start[0], it.start[1], it.end[1]
        if any(p == q and i < b and a < j for q, a, b in taken):
            note = f"差し替え案: {it.edit}" if it.edit else "削除案"
            ready[n] = Item(it.start, it.end, it.author, it.date,
                            f"{it.comment}\n{note}" if it.comment else note,
                            None, it.parent, it.key)
            downgraded.append(("", "ほかの提案と重なる"))
        else:
            taken.append((p, i, j))
    w.apply(ready)
    w.save(out)
    verify(before, Docx(out), ready)
    return ready, downgraded


def verify(before: Docx, after: Docx, items):
    ours = {(it.author, it.date) for it in items if it.edit is not None}
    problems = []

    def view(d, new):
        out = []
        for p in d.paras:
            row = []
            for u in p.units:
                ch = (u.change[0], u.change[1], wget(u.change[2], "date")) if u.change else None
                if new and ch and (ch[1], ch[2]) in ours:
                    if ch[0] == "ins":
                        continue
                    ch = None
                row.append((u.char, ch))
            out.append(row)
        return out

    if view(before, False) != view(after, True):
        problems.append("本文または既存の変更履歴が変わりました")
    for cid, c in before.comments.items():
        a = after.comments.get(cid)
        if not a or any(a[k] != c[k] for k in ("author", "date", "text", "parent", "done")):
            problems.append(f"既存コメント {cid} が変わりました")
    want = len(before.comments) + sum(it.comment is not None for it in items)
    if len(after.comments) != want:
        problems.append(f"コメント数が合いません ({len(after.comments)} / {want})")
    touched = {DOC, RELS, "[Content_Types].xml", before.comments_part, before.ex_part}
    for n, data in before.parts.items():
        if n not in touched and after.parts.get(n) != data:
            problems.append(f"{n} が変わりました")
    if problems:
        after.path.unlink(missing_ok=True)
        raise ReviewError("出力を破棄しました: " + " / ".join(problems))


# ---------------------------------------------------------------- add

def find_anchor(d: Docx, anchor, context=""):
    """anchor の位置をすべて返す。削除済みの文字を除いた見た目の文字列で探す。"""
    want, ctx = norm(anchor), norm(context)
    hits = []
    for pi, p in enumerate(d.paras):
        idx = [i for i, u in enumerate(p.units) if not (u.change and u.change[0] == "del")]
        text = norm("".join(p.units[i].char for i in idx))
        if ctx and ctx not in text:
            continue
        k = text.find(want)
        while k >= 0:
            hits.append(((pi, idx[k]), (pi, idx[k + len(want) - 1] + 1)))
            k = text.find(want, k + 1)
    if ctx and len(hits) > 1:      # 文脈の中にある候補だけに絞る
        inside = []
        for s, e in hits:
            p = d.paras[s[0]]
            text = norm(p.text(lambda u: not (u.change and u.change[0] == "del")))
            vis = sum(1 for u in p.units[:s[1]] if not (u.change and u.change[0] == "del"))
            c = text.find(ctx)
            if c <= vis and vis + len(want) <= c + len(ctx):
                inside.append((s, e))
        hits = inside or hits
    return hits


def cmd_add(a):
    d = Docx(a.docx)
    rows = json.loads(Path(a.comments).read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items, bad = [], []
    for n, r in enumerate(rows, 1):
        if "reply_to" in r:
            to = r["reply_to"]
            who, head = to.get("author", ""), to.get("starts_with", "").strip()
            hits = [c for c in d.comments.values() if who and head and c["author"] == who
                    and c["text"].strip().startswith(head)]
            why = ("reply_to の author と starts_with、comment が必要 (anchor と edit は不可)"
                   if not (who and head and r.get("comment")) or "anchor" in r or "edit" in r
                   else "返信先が見つからない" if not hits
                   else f"返信先が {len(hits)} 件ある。starts_with を長くする" if len(hits) > 1
                   else "返信先が本文の範囲に付いていない" if not {"start", "end"} <= hits[0].keys()
                   else "")
            if why:
                bad.append((n, head, why))
                continue
            c = hits[0]                # Word のスレッドは 1 段なので、根元のコメントに付ける
            root = d.comments[c["parent"]] if c["parent"] else c
            items.append(Item(c["start"], c["end"], r.get("author", a.author), now,
                              r["comment"], None, root["id"]))
            continue
        if not r.get("anchor") or not (r.get("comment") or "edit" in r):
            bad.append((n, r.get("anchor", ""), "anchor と、comment か edit が必要"))
            continue
        hits = find_anchor(d, r["anchor"], r.get("context", ""))
        if len(hits) != 1:
            why = "見つからない" if not hits else f"{len(hits)} か所に一致。context を足す"
            bad.append((n, r["anchor"], why))
            continue
        items.append(Item(*hits[0], r.get("author", a.author), now,
                          r.get("comment"), r.get("edit")))
    if bad:
        for n, anc, why in bad:
            print(f"[入れられない] {n} 件目: {why}: {anc[:80]}", file=sys.stderr)
        if not a.partial:
            print("1 件も書き込んでいません。直すか、--partial を付けてください", file=sys.stderr)
            return 2
    ready, down = write(d, items, a.out)
    report(a.out, ready, down)
    return 3 if bad else 0


def report(out, ready, down):
    print(f"出力: {out}")
    print(f"コメント {sum(i.comment is not None for i in ready)} 件 / "
          f"提案 {sum(i.edit is not None for i in ready)} 件")
    for old, why in down:
        print(f"[提案をコメントに変更] {why}: {old[:60]}")


# ---------------------------------------------------------------- transfer


def new_changes(orig: Docx, copy: Docx, reviewers):
    """写しで増えた提案の要素。担当者名で絞り、元ファイルにもある分は除く。"""
    def groups(d):
        out = collections.OrderedDict()
        for p in d.paras:
            for u in p.units:
                if u.change and u.change[1] in reviewers:
                    out.setdefault(id(u.change[2]), []).append(u)
        return out
    have = collections.Counter(
        (us[0].change[0], us[0].change[1], "".join(u.char for u in us))
        for us in groups(orig).values())
    fresh = set()
    for key, us in groups(copy).items():
        k = (us[0].change[0], us[0].change[1], "".join(u.char for u in us))
        if have[k]:
            have[k] -= 1
        else:
            fresh.add(key)
    return fresh


def cmd_transfer(a):
    orig, copy = Docx(a.original), Docx(a.reviewed)
    reviewers = set(a.reviewer)
    fresh = new_changes(orig, copy, reviewers)

    def is_new_ins(u):
        return bool(u.change) and u.change[0] == "ins" and id(u.change[2]) in fresh

    base = [norm(p.text(lambda u: not is_new_ins(u))) for p in copy.paras]
    old = [norm(p.text()) for p in orig.paras]
    pmap = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, old, False).get_opcodes():
        if tag == "equal":
            pmap.update(zip(range(i1, i2), range(j1, j2)))
    counts = collections.Counter(old)
    for i, t in enumerate(base):       # 空段落の増減でずれた分を、一意な本文で拾う
        if i not in pmap and t and counts[t] == 1 and base.count(t) == 1:
            pmap[i] = old.index(t)

    def locate(pos):
        pi, k = pos
        if pi not in pmap:
            return None
        return pmap[pi], sum(1 for u in copy.paras[pi].units[:k] if not is_new_ins(u))

    known = collections.Counter((c["author"], c["text"].strip()) for c in orig.comments.values())
    orig_by = {(c["author"], c["text"].strip()): c["id"] for c in orig.comments.values()}
    items, unplaced, skipped = [], [], []
    moved = {}
    for c in copy.comments.values():
        k = (c["author"], c["text"].strip())
        if known[k]:
            known[k] -= 1
            moved[c["id"]] = orig_by[k]
            continue
        if c["author"] not in reviewers:
            skipped.append(c)
            continue
        if c["done"]:
            continue
        s = locate(c["start"]) if "start" in c else None
        e = locate(c["end"]) if "end" in c else None
        if not s or not e or s > e:
            unplaced.append(("コメント", copy.anchor(c), c["text"]))
            continue
        key = "new:" + c["id"]
        moved[c["id"]] = key
        items.append(Item(s, e, a.rename.get(c["author"], c["author"]), c["date"],
                          c["text"], None, c["parent"], key))
    for it in items:
        it.parent = moved.get(it.parent) if it.parent else None

    for pi, p in enumerate(copy.paras):
        k = 0
        units = p.units
        while k < len(units):
            u = units[k]
            if not (u.change and id(u.change[2]) in fresh):
                k += 1
                continue
            j, author = k, u.change[1]
            while j < len(units) and units[j].change and id(units[j].change[2]) in fresh \
                    and units[j].change[1] == author:
                j += 1
            block = units[k:j]
            gone = "".join(x.char for x in block if x.change[0] == "del")
            new = "".join(x.char for x in block if x.change[0] == "ins")
            s, e = locate((pi, k)), locate((pi, j))
            if s is None:
                unplaced.append(("提案", gone, new))
            else:
                items.append(Item(s, e, a.rename.get(author, author),
                                  wget(u.change[2], "date"), None, new))
            k = j
    ready, down = write(orig, items, a.out)
    report(a.out, ready, down)
    for name in a.reviewer:      # Google 側の保存の遅れに気づくための目安
        dates = [c["date"] or "" for c in copy.comments.values() if c["author"] == name]
        print(f"[写しの内容] {name}: コメント {len(dates)} 件 / 最新 {max(dates, default='') or 'なし'}")
    for kind, anc, text in unplaced:
        print(f"[移せない] {kind} / 該当箇所: {anc[:60]!r} / 内容: {text[:200]!r}")
    for c in skipped:
        print(f"[対象外] {c['author']} のコメント: {c['text'][:80]!r}")
    direct = [t for i, t in enumerate(base) if t.strip() and i not in pmap]
    for t in direct:
        print(f"[本文の食い違い] 提案モードの外で変わった可能性: {t[:100]!r}")
    return 3 if unplaced or direct else 0


# ---------------------------------------------------------------- compare

def inline_diff(old, new):
    """変わった語だけを ~~削除~~ / **追加** で示し、離れた部分は省く。"""
    split = lambda t: re.findall(r"[A-Za-z0-9']+|\s+|.", t, re.S)
    x, y, out = split(old), split(new), []
    ops = difflib.SequenceMatcher(None, x, y, False).get_opcodes()
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        gone, came = "".join(x[i1:i2]), "".join(y[j1:j2])
        if tag == "equal":
            head = gone[:80] if n else ""
            tail = gone[-80:] if n < len(ops) - 1 else ""
            out.append(gone if len(gone) <= 160 else f"{head} … {tail}")
        else:
            out.append((f"~~{gone}~~" if gone else "") + (f"**{came}**" if came else ""))
    return "".join(out).replace("\n", " ")


def cmd_compare(a):
    sent, got = Docx(a.sent), Docx(a.received)
    ours = set(a.reviewer)

    def original(u):      # 返した版から、こちらの提案を除いた文章
        if not u.change:
            return True
        kind, who, _ = u.change
        return (kind == "del") if who in ours else (kind == "ins")

    def current(u):       # こちらの提案が未処理で残っている分は、変更とみなさない
        return original(u) if u.change and u.change[1] in ours else \
            not (u.change and u.change[0] == "del")

    old = [p.text(original) for p in sent.paras]
    new = [p.text(current) for p in got.paras]
    sm = difflib.SequenceMatcher(None, [norm(t) for t in old], [norm(t) for t in new], False)
    changed, md = {}, []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        before = "\n".join(t for t in old[i1:i2] if t.strip())
        after = "\n".join(t for t in new[j1:j2] if t.strip())
        for i in range(i1, i2):
            changed[i] = after
        if before or after:
            if i2 - i1 == j2 - j1 and all(old[i1:i2]) and all(new[j1:j2]):
                for i, j in zip(range(i1, i2), range(j1, j2)):
                    md += [f"### 段落 {i + 1}", "", f"> {inline_diff(old[i], new[j])}", ""]
                continue
            md += [f"### 段落 {i1 + 1}", "", "前:", "", f"> {before or '(なし)'}".replace("\n", "\n> "),
                   "", "後:", "", f"> {after or '(削除)'}".replace("\n", "\n> "), ""]
    kept = collections.Counter((c["author"], c["text"].strip()) for c in got.comments.values())
    replies = collections.defaultdict(list)
    for c in got.comments.values():
        if c["parent"]:
            p = got.comments[c["parent"]]
            replies[(p["author"], p["text"].strip())].append(c)
    rows, stats = [], collections.Counter()
    for c in sent.comments.values():
        if c["author"] not in ours:
            continue
        k = (c["author"], c["text"].strip())
        near = "start" in c and any(i in changed for i in range(c["start"][0], c["end"][0] + 1))
        state = "該当段落に変更あり" if near else "該当段落は変更なし"
        stats[state] += 1
        rows += [f"### {state}: {sent.anchor(c)[:80]}", "",
                 f"- コメントの残り方: {'残っている' if kept[k] else '消えている (解決済みか削除)'}",
                 "- こちらのコメント: " + c["text"].replace("\n", " ")]
        rows += [f"- 返信 ({r['author']}): " + r["text"].replace("\n", " ")
                 for r in replies[k] if r["author"] not in ours]
        rows.append("")
    before_keys = collections.Counter((c["author"], c["text"].strip())
                                      for c in sent.comments.values())
    fresh = []
    for c in got.comments.values():
        k = (c["author"], c["text"].strip())
        if before_keys[k]:
            before_keys[k] -= 1
        elif c["author"] not in ours:
            fresh += [f"- {c['author']} / 該当箇所: {got.anchor(c)[:80]} / "
                      + c["text"].replace("\n", " ")]
    blocks = sum(l.startswith("### ") for l in md)
    text = "\n".join([
        f"# 改訂版の点検: {got.path.name}", "",
        f"- 本文が変わった箇所: {blocks}",
        f"- こちらのコメント: {sum(stats.values())} 件 "
        f"(該当段落に変更あり {stats['該当段落に変更あり']} / 変更なし {stats['該当段落は変更なし']})",
        f"- 相手の新しいコメントと返信: {len(fresh)} 件", "",
        "「変更あり」は対応済みという意味ではない。中身を読んで判断する。", "",
        "## こちらのコメントの行方", "", *rows, "## 相手の新しいコメントと返信", "",
        *(fresh or ["(なし)"]), "", "## 本文の差分", "",
        "~~取り消し線~~ は消えた文字、**太字** は加わった文字。", "", *(md or ["(なし)"])])
    Path(a.out).write_text(text + "\n", encoding="utf-8")
    print(f"出力: {a.out}")
    print(f"変更箇所 {blocks} / 変更なしの段落に残る指摘 {stats['該当段落は変更なし']} / 新しいコメント {len(fresh)}")
    return 0


def rename_pair(v):
    old, sep, new = v.partition("=")
    if not sep or not old or not new:
        raise argparse.ArgumentTypeError("旧名=新名 の形で指定してください")
    return old, new


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add", help="コメント一覧 (JSON) を docx に入れる")
    p.add_argument("--docx", required=True)
    p.add_argument("--comments", required=True)
    p.add_argument("--author", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--partial", action="store_true", help="入れられない分を飛ばして書き出す")
    p.set_defaults(func=cmd_add)
    p = sub.add_parser("transfer", help="写しのコメントと提案を元ファイルへ移す")
    p.add_argument("--original", required=True)
    p.add_argument("--reviewed", required=True)
    p.add_argument("--reviewer", action="append", required=True, help="移す人の表示名 (複数可)")
    p.add_argument("--rename", action="append", type=rename_pair, default=[], metavar="旧名=新名")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_transfer)
    p = sub.add_parser("compare", help="返した版と改訂版を比べる")
    p.add_argument("--sent", required=True)
    p.add_argument("--received", required=True)
    p.add_argument("--reviewer", action="append", required=True, help="こちらの表示名 (複数可)")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_compare)
    a = ap.parse_args(argv)
    if a.cmd == "transfer":
        a.rename = dict(a.rename)
    try:
        return a.func(a)
    except (ReviewError, OSError, ValueError, zipfile.BadZipFile) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
