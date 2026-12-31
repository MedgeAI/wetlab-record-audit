from io import BytesIO
import json
from zipfile import ZipFile

from scripts import strict_qc, final_acceptance as final
from tests.test_schema import PackageFixture, record


class FinalTests(PackageFixture):
    def setUp(self):
        super().setUp()
        self.hist = self.home/"history"
        self.hist.mkdir()
        self.idx = self.home/"example.db"
        self.zip = self.package(record(3))

    def make(self, folder, code, file, value):
        with ZipFile(folder/(code+".zip"), "w") as z:
            z.writestr("meta.json", json.dumps({"record_id":code}))
            z.writestr(file, value)

    def build(self):
        return final.build(self.idx,[self.hist],[self.zip.parent])

    def test_strict_and_history(self):
        self.make(self.hist, "OLD", "renamed.txt",self.raw.read_bytes())
        self.build()
        result, sheet = strict_qc.inspect(self.zip,final_index=self.idx)
        self.assertEqual(result["final_check"]["hits"][0][2],"OLD")
        self.assertEqual(10,sum(k.startswith("final:") for k in sheet["evidence_review"]))
        self.assertTrue(all(r["status"]=="unknown" for r in sheet["evidence_review"].values()))
        self.assertNotEqual(result["status"],"review_complete")
        self.assertRaises(ValueError,final.build,self.idx,[self.hist],[self.hist])

    def test_embedded_media_and_same_batch(self):
        doc=BytesIO()
        with ZipFile(doc,"w") as z:
            z.writestr("word/media/image1.png",b"demo")
        self.make(self.hist,"OLD","table.docx",doc.getvalue())
        self.make(self.zip.parent,"SECOND","original.png",b"demo")
        self.make(self.zip.parent,"OTHER","another.png",b"demo")
        self.build()
        report = final.match(self.zip.parent/"SECOND.zip",self.idx)
        self.assertEqual({r[2] for r in report["hits"]},{"OLD","OTHER"})
        self.assertIn("!/word/media",str(report["hits"]))

    def test_fail_closed_and_auxiliary(self):
        self.assertRaises(ValueError,final.match,self.zip,self.idx)
        d={"status":"pass","basis":"未查","source":"abc.png","prompt":{"examples":["TEST1"]}}
        bad={"final:1":d,"final:7":d,"final:match:0":d}
        self.assertGreaterEqual(len(final.evidence_errors(bad,["sample.txt"])),3)
        d["basis"]="共用辅助材料 TEST1 示例说明书第2页"
        self.assertEqual(final.evidence_errors({"final:match:0":d},[]),[])
        d["basis"]="独立批次 TEST1 仅编号不同"
        self.assertTrue(final.evidence_errors({"final:match:0":d},[]))

    def test_combine(self):
        self.make(self.hist, "OLD","old.txt",b"example")
        self.build()
        self.make(self.hist, "NEW","new.txt",b"another")
        other=self.home/"同事 #1.db"
        final.build(other,[self.hist],[self.zip.parent])
        before = other.read_bytes()
        self.assertEqual(final.combine(self.idx,other)["counts"]["历史"],2)
        self.assertEqual(other.read_bytes(), before)
        self.assertRaises(ValueError,final.combine,self.idx,other)
