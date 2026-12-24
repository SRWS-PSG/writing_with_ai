"""docx_review.py のテスト。Word 形式の最小の docx をその場で組み立てて使う。"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import docx_review as dr  # noqa: E402

W = dr.NS_W
CT_HEAD = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
           '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
           '<Default Extension="xml" ContentType="application/xml"/>'
           f'<Override PartName="/word/document.xml" ContentType="{dr.CT}document.main+xml"/>')


def r(text, extra=""):
    return f'<w:r>{extra}<w:t xml:space="preserve">{text}</w:t></w:r>'


def ins(text, who, n):
    return f'<w:ins w:id="{n}" w:author="{who}" w:date="2026-01-01T00:00:00Z">{r(text)}</w:ins>'


def dele(text, who, n):
    return (f'<w:del w:id="{n}" w:author="{who}" w:date="2026-01-01T00:00:00Z">'
            f'<w:r><w:delText xml:space="preserve">{text}</w:delText></w:r></w:del>')


def note(cid, inner):
    return (f'<w:commentRangeStart w:id="{cid}"/>{inner}<w:commentRangeEnd w:id="{cid}"/>'
            f'<w:r><w:commentReference w:id="{cid}"/></w:r>')


def fld(text, code=' ADDIN ZOTERO_ITEM CSL_CITATION {"id":1} '):
    f = lambda k: f'<w:r><w:fldChar w:fldCharType="{k}"/></w:r>'
    return (f("begin") + f'<w:r><w:instrText xml:space="preserve">{code}</w:instrText></w:r>'
            + f("separate") + r(text) + f("end"))


def make(path, paras, comments=(), threads=()):
    """comments: (id, author, text, paraId) / threads: (paraId, 親の paraId)"""
    body = "".join(f"<w:p>{p}</w:p>" for p in paras)
    ct, rels = CT_HEAD, ""
    parts = {"word/document.xml":
             f'<w:document xmlns:w="{W}"><w:body>{body}<w:sectPr/></w:body></w:document>',
             "word/styles.xml": f'<w:styles xmlns:w="{W}"/>'}
    if comments:
        parts["word/comments.xml"] = (
            f'<w:comments xmlns:w="{W}" xmlns:w14="{dr.NS_W14}">' + "".join(
                f'<w:comment w:id="{i}" w:author="{a}" w:date="2026-01-01T00:00:00Z">'
                f'<w:p w14:paraId="{p}">{r(t)}</w:p></w:comment>' for i, a, t, p in comments)
            + "</w:comments>")
        ct += f'<Override PartName="/word/comments.xml" ContentType="{dr.CT}comments+xml"/>'
        rels += f'<Relationship Id="rId8" Type="{dr.REL}" Target="comments.xml"/>'
    if threads:
        parts["word/commentsExtended.xml"] = (
            f'<w15:commentsEx xmlns:w15="{dr.NS_W15}">' + "".join(
                f'<w15:commentEx w15:paraId="{a}" w15:paraIdParent="{b}" w15:done="0"/>'
                for a, b in threads) + "</w15:commentsEx>")
        ct += (f'<Override PartName="/word/commentsExtended.xml" '
               f'ContentType="{dr.CT}commentsExtended+xml"/>')
        rels += f'<Relationship Id="rId9" Type="{dr.REL_EX}" Target="commentsExtended.xml"/>'
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    parts["[Content_Types].xml"] = ct + "</Types>"
    parts["_rels/.rels"] = (
        f'<Relationships xmlns="{rel_ns}"><Relationship Id="rId1" Target="word/document.xml" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
        '</Relationships>')
    parts["word/_rels/document.xml.rels"] = f'<Relationships xmlns="{rel_ns}">{rels}</Relationships>'
    with zipfile.ZipFile(path, "w") as z:
        for k, v in parts.items():
            z.writestr(k, v)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.src, self.out = self.t / "src.docx", self.t / "out.docx"

    def run_cli(self, *args):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            code = dr.main([str(a) for a in args])
        return code, o.getvalue() + e.getvalue()

    def add(self, rows, *extra):
        j = self.t / "c.json"
        j.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return self.run_cli("add", "--docx", self.src, "--comments", j,
                            "--author", "Claude", "--out", self.out, *extra)

    def transfer(self, copy, *extra):
        return self.run_cli("transfer", "--original", self.src, "--reviewed", copy,
                            "--reviewer", "YK", "--out", self.out, *extra)


class AddTest(Base):
    def test_comment_mid_run_keeps_text_and_existing_comment(self):
        make(self.src, [note(3, r("Old ")) + r("we found that A &amp; B differ")],
             [(3, "SY", "既存", "00000001")])
        code, log = self.add([{"anchor": "found that A & B", "comment": "一行目\n二行目"}])
        self.assertEqual(code, 0, log)
        d = dr.Docx(self.out)
        self.assertEqual(d.paras[0].text(), "Old we found that A & B differ")
        got = {c["text"]: d.anchor(c) for c in d.comments.values()}
        self.assertEqual(got, {"既存": "Old ", "一行目\n二行目": "found that A & B"})

    def test_creates_comment_parts_when_missing(self):
        make(self.src, [r("Hello world")])
        self.assertEqual(self.add([{"anchor": "world", "comment": "x"}])[0], 0)
        with zipfile.ZipFile(self.out) as z:
            self.assertIn(b"comments+xml", z.read("[Content_Types].xml"))
            self.assertIn(b"comments.xml", z.read("word/_rels/document.xml.rels"))

    def test_edit_is_tracked(self):
        make(self.src, [r("The risk were high.", "<w:rPr><w:b/></w:rPr>")])
        self.assertEqual(self.add([{"anchor": "were", "edit": "was", "comment": "数"}])[0], 0)
        p = dr.Docx(self.out).paras[0]
        kept = lambda k: p.text(lambda u: not u.change or u.change[0] == k)
        self.assertEqual((kept("del"), kept("ins")), ("The risk were high.", "The risk was high."))

    def test_edit_inside_citation_field_becomes_comment(self):
        make(self.src, [r("Known ") + fld("(Smith 2020)") + r(".")])
        code, log = self.add([{"anchor": "Smith 2020", "edit": "Jones 2021"}])
        self.assertEqual(code, 0)
        self.assertIn("フィールド", log)
        d = dr.Docx(self.out)
        self.assertIn("差し替え案: Jones 2021", [c["text"] for c in d.comments.values()])
        self.assertIn(b"ZOTERO_ITEM", d.parts[dr.DOC])

    def test_edit_inside_other_change_becomes_comment(self):
        make(self.src, [r("a ") + ins("new words", "SY", 5) + r(" b")])
        code, log = self.add([{"anchor": "words", "edit": "terms"}])
        self.assertEqual(code, 0)
        self.assertIn("変更履歴", log)

    def test_ambiguous_or_missing_writes_nothing(self):
        make(self.src, [r("dose and dose")])
        code, log = self.add([{"anchor": "dose", "comment": "x"}, {"anchor": "zzz", "comment": "y"}])
        self.assertEqual(code, 2)
        self.assertIn("2 か所", log)
        self.assertFalse(self.out.exists())

    def test_context_disambiguates(self):
        make(self.src, [r("dose and dose")])
        code, _ = self.add([{"anchor": "dose", "context": "and dose", "comment": "x"}])
        self.assertEqual(code, 0)
        c, = dr.Docx(self.out).comments.values()
        self.assertEqual(c["start"], (0, 9))

    def test_overlapping_edits(self):
        make(self.src, [r("one two three")])
        code, log = self.add([{"anchor": "one two", "edit": "1 2"}, {"anchor": "two", "edit": "2"}])
        self.assertEqual(code, 0, log)
        self.assertIn("重なる", log)

    def test_reply_to_existing_comment(self):
        make(self.src, [note(1, note(2, r("Alpha"))) + r(" beta.")],
             [(1, "SY", "これでよいですか", "0000000A"), (2, "YK", "確認中", "0000000B")],
             [("0000000B", "0000000A")])
        for start in ("これで", "確認"):        # 返信への返信も、根元のスレッドに付く
            self.out.unlink(missing_ok=True)
            who = "SY" if start == "これで" else "YK"
            code, log = self.add([{"reply_to": {"author": who, "starts_with": start},
                                   "comment": "よいです"}])
            self.assertEqual(code, 0, log)
            d = dr.Docx(self.out)
            new = next(c for c in d.comments.values() if c["text"] == "よいです")
            self.assertEqual((new["parent"], d.anchor(new)), ("1", "Alpha"))
            self.assertEqual(len(d.comments), 3)

    def test_reply_target_must_be_unique(self):
        make(self.src, [note(1, r("Alpha")) + note(2, r(" beta"))],
             [(1, "SY", "質問A", "0000000A"), (2, "SY", "質問B", "0000000B")])
        for to in ({"author": "SY", "starts_with": "質問"}, {"author": "SY", "starts_with": "無い"},
                   {"author": "SY", "starts_with": ""}):
            code, _ = self.add([{"reply_to": to, "comment": "x"}])
            self.assertEqual(code, 2)
            self.assertFalse(self.out.exists())

    def test_refuses_to_overwrite_source(self):
        make(self.src, [r("x")])
        self.out = self.src
        self.assertEqual(self.add([{"anchor": "x", "comment": "c"}])[0], 1)


class TransferTest(Base):
    """写し側は、Google が書き直したように run の切れ目とフィールドが変わっている。"""

    def test_moves_comments_edits_and_replies(self):
        make(self.src, [r("Intro."), note(1, r("Known ")) + fld("(Smith)") + r(" fact is good."), r("End.")],
             [(1, "SY", "質問", "0000000A")])
        copy = make(self.t / "copy.docx", [
            r("Intro."), "",
            '<w:commentRangeStart w:id="0"/><w:commentRangeStart w:id="1"/>' + r("Known ")
            + '<w:commentRangeEnd w:id="0"/><w:commentRangeEnd w:id="1"/>' + r("(Sm")
            + note(2, r("ith) fact")) + r(" is ") + dele("good", "YK", 90) + ins("robust", "YK", 91)
            + r(".") + ins(" Yes", "YK", 92), r("End.")],
            [(0, "SY", "質問", "0000000B"), (1, "YK", "回答", "0000000C"), (2, "YK", "ここ", "0000000D")],
            [("0000000C", "0000000B")])
        code, log = self.transfer(copy)
        self.assertEqual(code, 0, log)
        d = dr.Docx(self.out)
        by = {c["text"]: c for c in d.comments.values()}
        self.assertEqual(d.anchor(by["ここ"]), "ith) fact")
        self.assertEqual(by["回答"]["parent"], "1")
        self.assertEqual(len(by), 3)
        self.assertEqual(d.paras[1].text(lambda u: not u.change or u.change[0] == "ins"),
                         "Known (Smith) fact is robust. Yes")
        self.assertIn(b"ZOTERO_ITEM", d.parts[dr.DOC])

    def test_reports_unplaced_and_direct_edits(self):
        make(self.src, [r("Alpha beta."), r("Same.")])
        copy = make(self.t / "copy.docx", [note(1, r("Alpha gamma.")), r("Same.")],
                    [(1, "YK", "見て", "00000001")])
        code, log = self.transfer(copy)
        self.assertEqual(code, 3)
        self.assertIn("[移せない]", log)
        self.assertIn("[本文の食い違い]", log)

    def test_other_authors_are_not_moved(self):
        make(self.src, [r("Alpha")])
        copy = make(self.t / "copy.docx", [note(1, r("Alpha"))], [(1, "別人", "x", "00000001")])
        code, log = self.transfer(copy)
        self.assertIn("[対象外]", log)
        self.assertEqual(len(dr.Docx(self.out).comments), 0)

    def test_rename_author(self):
        make(self.src, [r("Alpha")])
        copy = make(self.t / "copy.docx", [note(1, r("Alpha"))], [(1, "YK", "x", "00000001")])
        self.transfer(copy, "--rename", "YK=Y. Kataoka")
        self.assertEqual([c["author"] for c in dr.Docx(self.out).comments.values()], ["Y. Kataoka"])


class CompareTest(Base):
    def test_states_and_new_comments(self):
        sent = make(self.src, [note(1, r("First claim.")), note(2, r("Second claim."))],
                    [(1, "YK", "弱める", "00000001"), (2, "YK", "根拠は", "00000002")])
        got = make(self.t / "v2.docx", [r("First, weaker claim."), note(2, r("Second claim."))
                   + note(3, "")],
                   [(2, "YK", "根拠は", "00000002"), (3, "SY", "相談したい", "00000003")],
                   [("00000003", "00000002")])
        md = self.t / "r.md"
        code, log = self.run_cli("compare", "--sent", sent, "--received", got,
                                 "--reviewer", "YK", "--out", md)
        self.assertEqual(code, 0, log)
        text = md.read_text(encoding="utf-8")
        self.assertIn("### 該当段落に変更あり: First claim.", text)
        self.assertIn("### 該当段落は変更なし: Second claim.", text)
        self.assertIn("消えている", text)
        self.assertIn("返信 (SY): 相談したい", text)

    def test_pending_own_suggestion_is_not_a_change(self):
        edit = note(1, dele("clear ", "YK", 5) + ins("small ", "YK", 6)) + r("difference.")
        c = [(1, "YK", "弱める", "00000001")]
        sent = make(self.src, [edit], c)
        for name, body, want in (("same", edit, "該当段落は変更なし"),
                                 ("taken", note(1, r("small ")) + r("difference."),
                                  "該当段落に変更あり")):
            md = self.t / f"{name}.md"
            self.run_cli("compare", "--sent", sent, "--received",
                         make(self.t / f"{name}.docx", [body], c), "--reviewer", "YK", "--out", md)
            self.assertIn(f"### {want}", md.read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
