"""结构签名与例句入库，纯离线。"""
import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kaju_core.learn import phrases as P
from kaju_core.learn.shape import Shape, signature, strong_skeleton, shape_similarity

TITLES = ("队长", "学姐")
FIRST = "是因为下雨还是赶车？"
SECOND = "是因为苹果太酸还是糖放少了呀"
OTHER = "是看球还是下棋"
PLAIN = "窗台上有一盆花"


def key(text):
    return strong_skeleton(signature(text, titles=TITLES, example=True))


def row(i, line=PLAIN, status="active"):
    return {"id": i, "t": 1, "line": line, "situation": "问候", "status": status}


def add(lines, *, policy=True, existing=(), base=(), vecs=None, maximum=200):
    d = {"items": list(existing), "next_id": 100}
    candidates = [row(i, text) for i, text in enumerate(lines)]
    st = P.add(d, candidates, vecs or [[1]] * len(lines), list(base), 2, "day", maximum,
               shape_policy={} if policy is True else policy, titles=TITLES)
    return st, d


class Structures(unittest.TestCase):
    def test_lines(self):
        original = "队长来啦！ / &&挥手&& / 今天吃什么呀？"
        shape = signature(original, titles=TITLES, example=True)
        self.assertEqual(shape, signature("队长来啦\n\n今天吃什么呀？", titles=TITLES))
        self.assertEqual((shape.lines, shape.first_tail, shape.last_tail), (2, "啦", "呀"))
        self.assertEqual(signature("https://site.test/dir/name / 这里", example=True).lines, 2)
        self.assertEqual(signature("&&笑&&\n  \n！！").lines, 0)
        with self.assertRaises(FrozenInstanceError):
            shape.lines = 3
        self.assertIn("&&挥手&&", original)

    def test_choices(self):
        self.assertTrue(key(FIRST))
        self.assertEqual(key(FIRST), key(SECOND))
        self.assertNotEqual(key(FIRST), key(OTHER))
        self.assertEqual(key(OTHER), key("是香草 / 还是柠檬？"))
        for s in ("还是早点睡", "我还是想吃", "是还是", "是因为…还是回家", "是下雨还是呢？", "是看书还是因为…"):
            self.assertIsNone(key(s), s)

    def test_addresses(self):
        self.assertTrue(key("学姐回来了 / 难道还要继续吗？"))
        self.assertEqual(key("队长来了呀 / 今天好热呢"), key("学姐回来啦 / 窗外下雨呀"))
        self.assertTrue(key("学姐回来啊 / 风大呢"))
        self.assertIsNone(key("天气好呀 / 明天呢"))
        self.assertIsNone(strong_skeleton(signature("队长来啦\n吃饭呢")))
        self.assertEqual(signature("辛苦了队长", titles=TITLES).address, "end")
        for text in ("好奇", "我好奇呢", "呢", "学姐你好 / 今天好奇呢", "晚安", "风大 / 下雨", "什么呀？"):
            self.assertIsNone(key(text), text)
            self.assertNotEqual(signature(text).question, "rhetorical")

    def test_weights(self):
        a = Shape(2, "start", "啊", "呢", "ask", "choice", "但是")
        self.assertEqual(shape_similarity(a, a), 1)
        for field, w in zip(Shape.__annotations__, [.15, .20, .15, .10, .15, .20, .05]):
            self.assertAlmostEqual(shape_similarity(a, replace(a, **{field: 0 if field == "lines" else ""})), 1-w)
        self.assertEqual(shape_similarity(signature(""), signature("")), 0)
        self.assertLessEqual(shape_similarity(signature("晚安"), signature("开饭")), .15)
        self.assertEqual(signature("回家了\n可是没带钥匙").transition, "可是")


class Quotas(unittest.TestCase):
    def test_window(self):
        rows = [row(i, FIRST if i < 4 else PLAIN) for i in range(24)]
        self.assertFalse(P.shape_allowed(SECOND, rows))
        self.assertTrue(P.shape_allowed(SECOND, list(reversed(rows + [row(24)]))))
        rows[4]["t"] = 0
        self.assertFalse(P.shape_allowed(SECOND, rows + [row(24)]))
        for status in ("pushed", "deleted", "removed"):
            rows[1]["status"] = status
            self.assertTrue(P.shape_allowed(SECOND, rows))

    def test_ratio(self):
        rows = [row(i, FIRST if i < 6 else PLAIN) for i in range(35)]
        self.assertTrue(P.shape_allowed(SECOND, rows[:29]))
        self.assertFalse(P.shape_allowed(SECOND, rows[:30]))
        self.assertTrue(P.shape_allowed(SECOND, rows[:34]))
        self.assertFalse(P.shape_allowed(SECOND, rows[:30] + [row(i, status="pushed") for i in range(20)]))
        self.assertTrue(P.shape_allowed(PLAIN, rows[:30]))

    def test_at_capacity(self):
        rows = [row(i, FIRST if 1 <= i <= 5 else PLAIN) for i in range(29)]
        policy = {"min_active": 20}
        self.assertEqual(add([SECOND], existing=rows, maximum=29, policy=policy)[1]["next_id"], 100)
        self.assertEqual(add([SECOND], existing=rows, maximum=30, policy=policy)[1]["next_id"], 101)

    def test_before_limit(self):
        items = [row(i, line) for i, line in enumerate((FIRST, SECOND, PLAIN, OTHER))]
        self.assertEqual(P.diversify_candidates(items, [], 2, policy={}), [items[0], items[2]])
        self.assertEqual(P.diversify_candidates(items, [row(i, FIRST) for i in range(4)], 2, policy={}), items[2:])
        self.assertEqual(P.diversify_candidates(items, [], 2, policy={"enabled": False}), items[:2])
        self.assertEqual(P.diversify_candidates(items, [], 0, policy={}), [])

    def test_insert(self):
        st, d = add([FIRST, SECOND, OTHER, PLAIN])
        self.assertEqual((st["new"], d["next_id"]), (3, 103))
        self.assertEqual([x["line"] for x in P.active(d)], [FIRST, OTHER, PLAIN])
        self.assertEqual(add([SECOND], existing=[row(i, FIRST) for i in range(4)])[1]["next_id"], 100)
        self.assertEqual(add([SECOND], base=[FIRST]*6)[0]["new"], 1)
        self.assertEqual(add([FIRST, SECOND], vecs=[[], [1]])[1]["items"][0]["line"], SECOND)
        self.assertEqual(add([FIRST, SECOND], base=[FIRST])[1]["items"][0]["line"], SECOND)
        self.assertEqual(add([FIRST], existing=[row(2), row(1)], maximum=2)[1]["items"][1]["status"], "pushed")

    def test_disabled(self):
        for policy in (None, False, {"enabled": False}, {"shape_enabled": False}):
            self.assertEqual(add([FIRST, SECOND], policy=policy)[0], {"new": 2, "same": 0})
            self.assertEqual(add([FIRST], base=[FIRST], policy=policy)[0], {"new": 0, "same": 1})
        self.assertTrue(P.too_close("这句的内容完全相同", ["这句的内容完全相同 / 后面还有"]))


if __name__ == "__main__":
    unittest.main()
