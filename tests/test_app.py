import os
import tempfile
import unittest

from app import create_app, get_db

# 测试数据约定（单位：UTC 毫秒）：
#   起跑时刻 START = 1_000_000
#   有效圈时 100_000 ~ 200_000 ms
#   正常过线：1_150_000 / 1_300_000 / 1_450_000（圈时均为 150_000）
START = "1000000"


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app({
            "DATABASE": os.path.join(self.tmp.name, "test.db"),
            "TESTING": True,
            "SECRET_KEY": "test",
        })
        self.c = self.app.test_client()
        # 比赛：3 圈，有效圈时 100~200 秒
        r = self.c.post("/races/new", data={
            "name": "测试赛", "lap_count": "3",
            "min_lap": "100000", "max_lap": "200000",
        }, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.c.post("/races/1/participants/add", data={"bib": "A1", "start": START})
        self.c.post("/races/1/participants/add", data={"bib": "A2", "start": START})

    def tearDown(self):
        self.tmp.cleanup()

    def upload(self, text):
        return self.c.post("/races/1/upload", data={"paste": text},
                           follow_redirects=True)

    def reading_id(self, uid):
        with self.app.app_context():
            row = get_db().execute(
                "SELECT id FROM readings WHERE reading_uid = ?", (uid,)).fetchone()
            return row["id"] if row else None

    def confirmations(self, bib):
        with self.app.app_context():
            rows = get_db().execute(
                "SELECT lap_no, reading_id FROM confirmations "
                "WHERE race_id = 1 AND bib = ?", (bib,)).fetchall()
            return {r["lap_no"]: r["reading_id"] for r in rows}

    # ---------- 页面可访问 ----------

    def test_pages_render(self):
        for url in ["/", "/races/1", "/races/1/participants", "/races/1/upload",
                    "/races/1/downloads", "/races/1/edit",
                    "/races/1/bibs/A1/review"]:
            rv = self.c.get(url)
            self.assertEqual(rv.status_code, 200, url)

    # ---------- 上传 ----------

    def test_upload_and_dedupe_and_unknown_bib(self):
        r = self.upload("reading_uid,bib,cross_ms\n"
                        "r1,A1,1150000\nr2,A1,1300000\nr3,A1,1450000\n"
                        "r9,ZZ,1150000\n")
        self.assertIn("新增 4 条".encode(), r.data)
        self.assertIn("未登记参赛号 1 条".encode(), r.data)
        # 重复导入同一批：全部跳过
        r = self.upload("r1,A1,1150000\nr2,A1,1300000\n")
        self.assertIn("新增 0 条".encode(), r.data)
        self.assertIn("重复 2 条".encode(), r.data)

    # ---------- 完整流程：唯一 → 下载；补报 → 暂停；他人不受影响 ----------

    def test_download_pause_and_per_bib_independence(self):
        self.upload("r1,A1,1150000\nr2,A1,1300000\nr3,A1,1450000\n"
                    "s1,A2,1150000\ns2,A2,1300000\ns3,A2,1450000\n")
        # 分圈唯一，可下载
        rv = self.c.get("/races/1/bibs/A1/splits.csv")
        self.assertEqual(rv.status_code, 200)
        text = rv.data.decode()
        self.assertIn("lap_no,reading_uid,lap_ms", text)
        self.assertIn("1,r1,150000", text)
        self.assertIn("2,r2,150000", text)
        self.assertIn("3,r3,150000", text)
        # 备用机补报：A1 第 3 圈多一个候选 → 不再唯一 → 暂停下载
        self.upload("r4,A1,1452000\n")
        rv = self.c.get("/races/1/bibs/A1/splits.csv")
        self.assertEqual(rv.status_code, 409)
        # A2 不受影响，照常下载
        rv = self.c.get("/races/1/bibs/A2/splits.csv")
        self.assertEqual(rv.status_code, 200)
        # 下载页状态
        rv = self.c.get("/races/1/downloads")
        self.assertIn("分圈不唯一，已暂停下载".encode(), rv.data)
        self.assertIn("分圈唯一，可下载".encode(), rv.data)

    # ---------- 确认、重列候选、冲突 ----------

    def test_confirm_narrows_candidates(self):
        # 第 1 圈被连读两次：1148000 / 1150000
        self.upload("r1,A1,1148000\nr2,A1,1150000\n"
                    "r3,A1,1300000\nr4,A1,1450000\n")
        # 确认第 1 圈 = r2(1150000)
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": self.reading_id("r2")},
                        follow_redirects=True)
        self.assertIn("已确认读数 r2".encode(), r.data)
        self.assertEqual(self.confirmations("A1"), {1: self.reading_id("r2")})
        # 重列后分圈唯一
        rv = self.c.get("/races/1/bibs/A1/review")
        self.assertIn("1（唯一）".encode(), rv.data)

    def test_confirm_conflict_keeps_original(self):
        self.upload("r1,A1,1148000\nr2,A1,1150000\n"
                    "r3,A1,1300000\nr4,A1,1450000\n")
        id_r1, id_r2 = self.reading_id("r1"), self.reading_id("r2")
        self.c.post("/races/1/bibs/A1/confirm",
                    data={"lap_no": 1, "reading_id": id_r2})
        # 页面打开后该圈已被确认其它读数 → 冲突，保留原决定
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": id_r1},
                        follow_redirects=True)
        self.assertIn("冲突".encode(), r.data)
        self.assertIn("保留原决定".encode(), r.data)
        self.assertEqual(self.confirmations("A1"), {1: id_r2})
        # 重复确认同一读数 → 幂等提示
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": id_r2},
                        follow_redirects=True)
        self.assertIn("此前已确认".encode(), r.data)

    def test_confirm_incompatible_reading_rejected(self):
        # r2 距起跑仅 50ms < 最短圈时，不能作为第 1 圈
        self.upload("r1,A1,1150000\nr2,A1,1000050\n"
                    "r3,A1,1300000\nr4,A1,1450000\n")
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": self.reading_id("r2")},
                        follow_redirects=True)
        self.assertIn("无法与已确认的圈次拼成完整分圈".encode(), r.data)
        self.assertEqual(self.confirmations("A1"), {})

    def test_confirm_after_other_lap_confirmed_revalidates(self):
        # 模拟"页面打开后别的圈被确认"：确认按保存时的最新状态校验
        self.upload("r1,A1,1150000\nr2,A1,1300000\n"
                    "r3,A1,1310000\nr4,A1,1460000\n")
        # 先确认第 3 圈 = r4(1460000)
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 3, "reading_id": self.reading_id("r4")},
                        follow_redirects=True)
        self.assertIn("已确认读数 r4".encode(), r.data)
        # 再确认第 2 圈 = r2(1300000)：与 r4 兼容（160000ms），可保存
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 2, "reading_id": self.reading_id("r2")},
                        follow_redirects=True)
        self.assertIn("已确认读数 r2".encode(), r.data)
        # 再确认第 1 圈 = r1(1150000)：150000ms 合法，可保存
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": self.reading_id("r1")},
                        follow_redirects=True)
        self.assertIn("已确认读数 r1".encode(), r.data)
        # 全部确认后分圈唯一，可下载
        rv = self.c.get("/races/1/bibs/A1/splits.csv")
        self.assertEqual(rv.status_code, 200)

    def test_revoke(self):
        self.upload("r1,A1,1150000\nr2,A1,1300000\nr3,A1,1450000\n")
        self.c.post("/races/1/bibs/A1/confirm",
                    data={"lap_no": 2, "reading_id": self.reading_id("r2")})
        self.assertEqual(len(self.confirmations("A1")), 1)
        r = self.c.post("/races/1/bibs/A1/revoke",
                        data={"lap_no": 2}, follow_redirects=True)
        self.assertIn("已撤销".encode(), r.data)
        self.assertEqual(self.confirmations("A1"), {})

    def test_confirm_reading_of_other_bib_rejected(self):
        self.upload("r1,A1,1150000\nr2,A1,1300000\nr3,A1,1450000\n"
                    "s1,A2,1150000\n")
        r = self.c.post("/races/1/bibs/A1/confirm",
                        data={"lap_no": 1, "reading_id": self.reading_id("s1")},
                        follow_redirects=True)
        self.assertIn("不属于该参赛号".encode(), r.data)

    # ---------- 参赛号管理 ----------

    def test_bulk_participants_and_duplicate_bib(self):
        r = self.c.post("/races/1/participants/bulk", data={
            "bulk": "B1,1000000\nB2,2026-11-22T08:30:00Z\nA1,1000000\n"
        }, follow_redirects=True)
        self.assertIn("新增 2".encode(), r.data)
        self.assertIn("重复跳过 1".encode(), r.data)
        r = self.c.post("/races/1/participants/add",
                        data={"bib": "A1", "start": START},
                        follow_redirects=True)
        self.assertIn("已存在".encode(), r.data)


if __name__ == "__main__":
    unittest.main()
