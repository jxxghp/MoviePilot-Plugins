import os, sys, tempfile, unittest, logging
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor

# Restore the host modules before pytest collects other plugins.
with patch.dict(sys.modules):
    for name in ("app","app.sdk","app.sdk.plugin","app.sdk.logging","app.sdk.events",
                 "app.schemas","app.schemas.types","app.plugins","apscheduler",
                 "apscheduler.triggers","apscheduler.triggers.cron"):
        sys.modules[name] = ModuleType(name)
    sys.modules["app.plugins"].__path__ = [str(Path(__file__).resolve().parents[3]/"plugins.v3")]
    sys.modules["app.sdk.plugin"]._PluginBase = object
    sys.modules["app.sdk.logging"].logger = logging.getLogger()
    sys.modules["app.sdk.events"].eventmanager = Mock(register=lambda e: lambda f:f)
    sys.modules["app.schemas.types"].EventType = Mock()
    sys.modules["apscheduler.triggers.cron"].CronTrigger = Mock()
    jobs = sys.modules["app.sdk"].scheduler = Mock()
    from app.plugins.themelink import ThemeLink, scan

class Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.s, self.l = root/"剧集", root/"电视剧"
        self.a = self.s/"原名"/"Season1"/"a.mkv"
        self.b = self.l/"日番"/"新名 (2019)"/"Season 1"/"b.mkv"
        self.song = self.a.parents[1]/"theme.mp3"
        self.dest = self.b.parents[1]/"theme.mp3"
        self.a.parent.mkdir(parents=True)
        self.b.parent.mkdir(parents=True)
        self.a.write_bytes(b"video")
        self.song.write_bytes(b"fixture")
        os.link(self.a,self.b)

    def go(self):
        return scan(self.s,self.l,False,lambda msg:None)

    def test_movie(self):
        film=self.l/"电影分类"/"影片 (2026)"
        film.mkdir(parents=True)
        os.link(self.a,film/"正片.mkv")
        result=scan(self.s,self.l,False,movie=True)
        self.assertEqual(result["已创建"],1)
        self.assertTrue((film/"theme.mp3").samefile(self.song))
        self.assertFalse(self.dest.exists())

    def test_schedule(self):
        p=ThemeLink()
        jobs.reset_mock()
        p.init_plugin(dict(enabled=True, movies=True, transfer=False,cron="0 3 * * *"))
        self.assertTrue(p.get_service())
        p.transferred()
        jobs.add_plugin_once_job.assert_not_called()
        p.init_plugin(dict(enabled=True, timed=False))
        self.assertFalse(p.get_service())

    def test_preview(self):
        self.assertEqual(scan(self.s,self.l)["预览"],1)
        self.assertFalse(self.dest.exists())

    def test_concurrent(self):
        with ThreadPoolExecutor(3) as pool:
            results=list(pool.map(lambda _: self.go(),range(6)))
        self.assertEqual(sum(r.get("已创建",0) for r in results),1)
        self.assertTrue(self.song.samefile(self.dest))
        self.assertEqual(self.song.read_bytes(),b"fixture")
        self.assertTrue(self.a.samefile(self.b))

    def test_existing(self):
        self.dest.write_bytes(b"keep")
        self.assertEqual(self.go()["已有"],1)
        self.assertEqual(self.dest.read_bytes(),b"keep")

    def test_copy(self):
        self.b.unlink()
        self.b.write_bytes(self.a.read_bytes())
        self.assertEqual(self.go()["未匹配"],1)

    def test_conflict(self):
        other=self.l/"日番"/"另一部"
        other.mkdir()
        os.link(self.a,other/"episode.mkv")
        self.assertEqual(self.go()["歧义"],1)
        self.assertFalse(self.dest.exists())

    def test_error(self):
        with patch("os.link",side_effect=OSError(18,"EXDEV")):
            self.assertEqual(self.go()["错误"],1)
        self.assertFalse(self.dest.exists())

    def test_overlap(self):
        with self.assertRaises(ValueError):
            scan(self.s,self.s/"原名",False)

    def test_event(self):
        p=ThemeLink()
        self.b.unlink()
        p.init_plugin(dict(enabled=True,preview=False,source=self.s,library=self.l))
        jobs.add_plugin_once_job.call_args.args[2]()
        self.assertFalse(self.dest.exists())
        os.link(self.a,self.b)
        jobs.reset_mock()
        p.transferred()
        jobs.add_plugin_once_job.call_args.args[2]()
        self.assertTrue(self.dest.samefile(self.song))
        self.assertTrue(p.get_service())
        p.stop_service()
        self.assertFalse(p.get_service())

if __name__=="__main__":
    unittest.main()
