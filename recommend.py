"""롤 밴픽 추천기 (설치할 패키지 없음, model.json만 있으면 동작)

실행: 추천받기.bat 더블클릭, 또는  python recommend.py
"""
import bisect
import itertools
import json
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE_KO = ["탑", "정글", "미드", "원딜", "서폿"]
ROLE_ALIASES = {
    "탑": 0, "top": 0,
    "정글": 1, "정": 1, "jg": 1, "jungle": 1,
    "미드": 2, "미": 2, "mid": 2,
    "원딜": 3, "바텀": 3, "봇": 3, "ad": 3, "adc": 3, "bot": 3,
    "서폿": 4, "서포터": 4, "서폿터": 4, "sup": 4, "support": 4,
}
EMPTY = {"-", "?", "x", "_", "없음", "모름"}
APPLY_OFFROLE = False  # 비주류 라인 보정 사용 여부 (보류 중: 원인 확인 전까지 끔)
OFFROLE_SHARE = 0.2   # 챔피언 전체 판수 중 이 라인 비율이 이보다 낮으면 '비주류 라인 픽'
MIN_GAMES = 500       # 그 라인에서 이 판수 미만인 챔피언은 추천하지 않음 (model_config.json의 "min_games"로 변경)
COUNTER_SHARE = 0.01  # '카운터 당하면' 계산에 쓰는 상대 후보: 그 라인 픽률 1% 이상인 챔피언
TEAM_SAMPLES = 40     # 모르는 칸이 있을 때 팀 조합 점수를 평균 내는 표본 수
MY_MIN_POINTS = 100000  # 비주류 라인 픽을 추천에 보일 내 숙련도 기준 (12-28 분석: 10만 점부터 모델 예상보다 승률이 높음, 그 아래는 낮음)
# 비주류 라인 픽(라인 비율 OFFROLE_SHARE 미만) 처리. model_config.json의 "offrole_mode"로 변경:
#   "hide" = 내가 해 본 챔피언(숙련도 MY_MIN_POINTS 이상)이 아니면 추천에서 숨김 (기본)
#   "tag"  = 숨기지 않고 '장인 픽' 표시만
# 12-03 점검: 미드 신지드·탑 조이 같은 비주류 픽의 높은 승률은 그 챔피언 장인들의 승률이라
# 그 챔피언을 안 해 본 사람에게 추천하면 안 맞음.
OFFROLE_MODE = "hide"
FIT_WEIGHT = 1.0      # 추천순 점수 = 예상 승률(로짓) + FIT_WEIGHT × 조합 적합도(로짓). 0이면 승률순과 같음


def rec_score(win, fit):
    """추천순 점수: 승률이 높으면서 이 판 조합(상성·듀오·팀 균형)에도 맞는 챔피언이 위로."""
    p = min(max(win, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p)) + FIT_WEIGHT * fit


def load_my_mastery(folder=HERE):
    """내숙련도받기.bat으로 받아 둔 내 챔피언 숙련도 {챔피언: 점수}. 없으면 빈 dict."""
    path = os.path.join(folder, "my_mastery.json")
    try:
        with open(path, encoding="utf-8") as f:
            return {int(c): int(v[0] if isinstance(v, list) else v) for c, v in json.load(f).get("champs", {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def sigmoid(x):
    return 1 / (1 + math.exp(-x))


def norm(s):
    return "".join(s.split()).lower().replace("'", "").replace(".", "")


class Model:
    def __init__(self, path=os.path.join(HERE, "model.json")):
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        self.meta = m["meta"]
        self.champ = {(int(r), int(c)): w for r, d in m["champ"].items() for c, w in d.items()}
        self.lane = {(r, a, b): w for r, a, b, w in m["lane"]}
        self.cross = {(i, j, a, b): w for i, j, a, b, w in m["cross"]}
        self.duo = {(i, j, a, b): w for i, j, a, b, w in m["duo"]}
        self.games = {int(r): {int(c): n for c, n in d.items()} for r, d in m["role_games"].items()}
        self.role_total = {r: sum(d.values()) for r, d in self.games.items()}
        self.names = {int(k): v for k, v in m["names"].items()}
        self.min_games = MIN_GAMES
        self.offrole_mode = OFFROLE_MODE
        cfg_path = os.path.join(os.path.dirname(path), "model_config.json")
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                self.min_games = int(cfg.get("min_games", MIN_GAMES))
                self.offrole_mode = str(cfg.get("offrole_mode", OFFROLE_MODE))
            except (ValueError, OSError):
                pass
        self.my_mastery = load_my_mastery(os.path.dirname(path))
        self.team = m.get("team")
        if self.team:
            t = self.team
            self.attr = {int(c): dict(zip(t["attr_keys"], v)) for c, v in t["attr"].items()}
            parse = lambda d: {tuple(map(int, k.split(","))): v for k, v in d.items()}
            self.magic, self.amt, self.scaling = parse(t["magic"]), parse(t["amt"]), parse(t["scaling"])
        self.keys = {int(k): v for k, v in m.get("keys", {}).items()}  # 영문 키 (아이콘 파일 이름)
        # 조합 적합도 기준값: 그 챔피언이 '평균적인 판'에서 받는 상성·듀오·팀 조합 몫 (로짓)
        self.fit_base = {(int(r), int(c)): v for r, d in m.get("fit_base", {}).items() for c, v in d.items()}
        self.intercept = float(m.get("intercept", 0.0))  # 블루 진영 이점 (로짓)
        self.lookup = {}
        for cid, name in self.names.items():
            self.lookup[norm(name)] = cid
            self.lookup[norm(m["keys"][str(cid)])] = cid

    def compute_fit_base(self, drafts, per_role=300, seed=0):
        """실제 경기 조합(drafts: (블루 5명, 레드 5명))에 후보를 넣어 본 상성·듀오·팀 조합 몫의 평균.
        팀 조합 특성 중엔 '챔피언 고유값'처럼 작동하는 것(후반형, 마법 피해 비율)이 있어서,
        이걸 빼야 '이 판에서 평소보다 얼마나 맞는지'만 남는다."""
        rng = random.Random(seed)
        out = {}
        for role in range(5):
            cands = [c for c, n in self.games.get(role, {}).items() if n >= self.min_games]
            sums = {c: [0.0, 0] for c in cands}
            for blue, red in rng.sample(drafts, min(per_role, len(drafts))):
                us, them = list(blue), list(red)
                base_team = set(us + them)
                for c in cands:
                    if c in base_team:
                        continue
                    us[role] = c
                    v = self.pair_terms(us, them) - self.champ.get((role, c), 0.0)
                    if self.team:
                        v += self.team_score(us, them)
                    sums[c][0] += v
                    sums[c][1] += 1
            out[role] = {c: s / n for c, (s, n) in sums.items() if n}
        # 후보들 평균은 0으로 (상대적인 값만 의미 있음)
        for role, d in out.items():
            mu = sum(d.values()) / max(1, len(d))
            out[role] = {c: v - mu for c, v in d.items()}
        self.fit_base = {(r, c): v for r, d in out.items() for c, v in d.items()}
        return {str(r): {str(c): round(v, 5) for c, v in d.items()} for r, d in out.items()}

    # ---------- 이름 찾기
    def find(self, text):
        t = norm(text)
        if t in self.lookup:
            return self.lookup[t], None
        hits = sorted({cid for k, cid in self.lookup.items() if t and t in k})
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, f"'{text}' 챔피언을 못 찾았어요."
        return None, f"'{text}'가 여러 챔피언과 겹쳐요: " + ", ".join(self.names[h] for h in hits[:8])

    # ---------- 점수 (우리 팀 기준 로짓, 진영 효과 제외)
    def pair_terms(self, us, them):
        """us/them: 라인별 챔피언 id 리스트(5칸, 모르면 None). 둘 다 정해진 칸만 계산."""
        s = 0.0
        for r in range(5):
            if us[r] is not None:
                s += self.champ.get((r, us[r]), 0.0)
            if them[r] is not None:
                s -= self.champ.get((r, them[r]), 0.0)
        for r in range(5):
            a, b = us[r], them[r]
            if a is not None and b is not None:
                s += self.lane.get((r, a, b), 0.0) if a < b else -self.lane.get((r, b, a), 0.0)
        for i in range(5):
            for j in range(5):
                if i == j or us[i] is None or them[j] is None:
                    continue
                if (i, us[i]) < (j, them[j]):
                    s += self.cross.get((i, j, us[i], them[j]), 0.0)
                else:
                    s -= self.cross.get((j, i, them[j], us[i]), 0.0)
        for i in range(5):
            for j in range(i + 1, 5):
                if us[i] is not None and us[j] is not None:
                    s += self.duo.get((i, j, us[i], us[j]), 0.0)
                if them[i] is not None and them[j] is not None:
                    s -= self.duo.get((i, j, them[i], them[j]), 0.0)
        return s

    def pool(self, role, taken, min_share):
        d = self.games.get(role, {})
        tot = self.role_total.get(role, 1)
        cands = {c: n for c, n in d.items() if c not in taken and n / tot >= min_share}
        z = sum(cands.values()) or 1
        return {c: n / z for c, n in cands.items()}

    def expected_pairs(self, us, them, taken):
        """모르는 칸은 그 라인 픽률대로 나올 거라고 보고 평균 낸 점수 (챔피언·상성·듀오)."""
        base = self.pair_terms(us, them)
        total = base
        for side, team in (("us", us), ("them", them)):
            for r in range(5):
                if team[r] is not None:
                    continue
                dist = self.pool(r, taken, 0.002)
                exp = 0.0
                for c, p in dist.items():
                    t = list(team)
                    t[r] = c
                    full = self.pair_terms(t, them) if side == "us" else self.pair_terms(us, t)
                    exp += p * (full - base)   # 정해진 칸 기준으로 이 칸 하나가 더하는 값
                total += exp                   # (예전엔 base에 누적해서 앞 칸들 값이 지워지는 버그가 있었음)
        return total

    # ---------- 팀 조합 (AD/AP, 앞라인, CC, 이니시 ...)
    def profile(self, team):
        A = [self.attr.get(c, {}) for c in team]
        get = lambda k: [a.get(k, 0.0) for a in A]
        mags = [self.magic.get((r, c), 0.4) for r, c in enumerate(team)]
        amts = [self.amt.get((r, c), 15000.0) for r, c in enumerate(team)]
        tough, tank = get("tough"), get("tank")
        return {
            "magic_share": sum(m * a for m, a in zip(mags, amts)) / sum(amts),
            "tough": sum(tough), "cc": sum(get("cc")), "mob": sum(get("mob")), "util": sum(get("util")),
            "dmg": sum(get("dmg")), "engage": sum(get("engage")), "peel": sum(get("peel")),
            "poke": sum(get("poke")), "split": sum(get("split")), "fightmage": sum(get("fightmage")),
            "pick": sum(get("pick")),
            "frontline": float(sum(1 for x, t in zip(tough, tank) if x >= 3 or t > 0)),
            "scaling": sum(self.scaling.get((r, c), 0.0) for r, c in enumerate(team)),
        }

    def team_score(self, us, them):
        t = self.team
        pu, pt = self.profile(us), self.profile(them)
        f = [pu[k] - pt[k] for k in t["linear"]]
        for k, edges in t["bins"].items():
            v = [0.0] * (len(edges) + 1)
            v[bisect.bisect_right(edges, pu[k])] += 1
            v[bisect.bisect_right(edges, pt[k])] -= 1
            f.extend(v)
        for a, b in t["cross"]:
            f.append(pu[a] * pt[b] - pt[a] * pu[b])
        return sum(w * x for w, x in zip(t["weights"], f))

    def expected_team(self, us, them, taken, seed=7):
        if not self.team:
            return 0.0
        holes = [(side, r) for side, team in (("us", us), ("them", them)) for r in range(5) if team[r] is None]
        if not holes:
            return self.team_score(us, them)
        rng = random.Random(seed)  # 후보마다 같은 표본을 써서 비교가 공정하게
        pools = {r: self.pool(r, taken, 0.002) for _, r in holes}
        total = 0.0
        for _ in range(TEAM_SAMPLES):
            u, t, used = list(us), list(them), set(taken)
            for side, r in holes:
                items = [(c, p) for c, p in pools[r].items() if c not in used] or list(pools[r].items())
                c = rng.choices([c for c, _ in items], [p for _, p in items])[0]
                used.add(c)
                (u if side == "us" else t)[r] = c
            total += self.team_score(u, t)
        return total / TEAM_SAMPLES

    def expected(self, us, them, taken):
        return self.expected_pairs(us, them, taken) + self.expected_team(us, them, taken)

    def interaction(self, role, c, j, e):
        """우리 role 라인 챔피언 c 와 상대 j 라인 챔피언 e 사이의 상성 점수 (우리 기준)."""
        if j == role:
            return self.lane.get((role, c, e), 0.0) if c < e else -self.lane.get((role, e, c), 0.0)
        if (role, c) < (j, e):
            return self.cross.get((role, j, c, e), 0.0)
        return -self.cross.get((j, role, e, c), 0.0)

    def breakdown(self, us, them, role):
        """추천 챔피언 한 명이 승률에 주는 영향을 나눠서 (%p, 대략)."""
        c = us[role]
        champ = self.champ.get((role, c), 0.0)
        syn = 0.0
        for j in range(5):
            if j == role or us[j] is None:
                continue
            i, k = (role, j) if role < j else (j, role)
            syn += self.duo.get((i, k, us[i], us[k]), 0.0)
        vs = sum(self.interaction(role, c, j, them[j]) for j in range(5) if them[j] is not None)
        return [round(25 * x, 1) for x in (champ, syn, vs)]

    def team_notes(self, team):
        """정해진 챔피언만으로 본 우리 팀 조합 요약과 경고."""
        known = [(r, c) for r, c in enumerate(team) if c is not None]
        if not known or not self.team:
            return ""
        mags = [self.magic.get((r, c), 0.4) for r, c in known]
        amts = [self.amt.get((r, c), 15000.0) for r, c in known]
        magic = sum(m * a for m, a in zip(mags, amts)) / sum(amts)
        A = [self.attr.get(c, {}) for _, c in known]
        front = sum(1 for a in A if a.get("tough", 0) >= 3 or a.get("tank", 0) > 0)
        engage = sum(1 for a in A if a.get("engage", 0) > 0)
        cc = sum(a.get("cc", 0) for a in A)
        notes = [f"마법 피해 {magic * 100:.0f}%", f"앞라인 {front}명", f"이니시 {engage}명", f"CC 합계 {cc:.0f}"]
        warn = []
        if len(known) >= 3 and magic < 0.2:
            warn.append("AD 몰빵 (데이터상 마법 피해 20% 미만 팀 승률 45%)")
        if len(known) >= 4 and front == 0:
            warn.append("앞라인 없음 (승률 -1.5%p)")
        if len(known) >= 4 and engage == 0:
            warn.append("이니시 수단 없음 (승률 -2.5%p)")
        return ", ".join(notes) + (" | 주의: " + "; ".join(warn) if warn else "")

    # ---------- 상대 챔피언 라인 추정 (상대 라인은 밴픽 중에 안 보이니까)
    def assign_roles(self, enemy_ids, fixed):
        free_roles = [r for r in range(5) if fixed[r] is None]
        best, best_score = None, -1e18
        for roles in itertools.permutations(free_roles, len(enemy_ids)):
            sc = 0.0
            for c, r in zip(enemy_ids, roles):
                share = self.games.get(r, {}).get(c, 0) / max(1, self.role_total.get(r, 1))
                sc += math.log(share + 1e-5)
            if sc > best_score:
                best, best_score = roles, sc
        out = list(fixed)
        for c, r in zip(enemy_ids, best or []):
            out[r] = c
        return out

    # ---------- 추천
    def role_share(self, role, c):
        """챔피언 c의 전체 판수 중 이 라인 비율 (낮으면 비주류 라인 픽)."""
        tot = sum(self.games.get(k, {}).get(c, 0) for k in range(5))
        return self.games.get(role, {}).get(c, 0) / tot if tot else 0.0

    def offrole_delta(self, role, c):
        """비주류 라인 픽 보정 (로짓): 라인 비율 20% 미만이면 그 라인 강함을 비율만큼 0 쪽으로 줄임.
        그 라인에서 그 챔피언을 하는 사람이 주로 장인(또는 장난픽)이라 생기는 효과를 나에게 추천할 땐 빼기 위함.
        검증된 값이 아니라 보수적인 어림값."""
        s = self.role_share(role, c)
        if not APPLY_OFFROLE or s >= OFFROLE_SHARE:
            return 0.0
        return -(1 - s / OFFROLE_SHARE) * self.champ.get((role, c), 0.0)

    def assign_roles_dist(self, enemy_ids, fixed=None, k=6, mass=0.97):
        """상대 라인 배치 후보들과 확률 [(라인별 5칸, 확률)]. 확률 = 라인별 픽률 곱에 비례."""
        fixed = fixed or [None] * 5
        enemy_ids = list(enemy_ids)[:5]
        free_roles = [r for r in range(5) if fixed[r] is None]
        if not enemy_ids:
            return [(list(fixed), 1.0)]
        scored = []
        for roles in itertools.permutations(free_roles, len(enemy_ids)):
            sc = 0.0
            for c, r in zip(enemy_ids, roles):
                share = self.games.get(r, {}).get(c, 0) / max(1, self.role_total.get(r, 1))
                sc += math.log(share + 1e-5)
            scored.append((sc, roles))
        scored.sort(key=lambda x: -x[0])
        top = scored[0][0]
        ws = [math.exp(s - top) for s, _ in scored]
        z = sum(ws)
        out, acc = [], 0.0
        for (s, roles), w in zip(scored, ws):
            p = w / z
            t = list(fixed)
            for c, r in zip(enemy_ids, roles):
                t[r] = c
            out.append((t, p))
            acc += p
            if len(out) >= k or acc >= mass:
                break
        tot = sum(p for _, p in out)
        return [(t, p / tot) for t, p in out]

    def is_rare(self, row):
        return row.get("share", 1.0) < OFFROLE_SHARE

    def keep(self, row, mastery=None):
        """추천 목록에 보일지: 비주류 라인 픽은 내가 해 본 챔피언일 때만 (offrole_mode가 hide일 때)."""
        if self.offrole_mode != "hide" or not self.is_rare(row):
            return True
        mastery = self.my_mastery if mastery is None else mastery
        return mastery.get(row["champ"], 0) >= MY_MIN_POINTS

    def ban_suggestions(self, my_role, taken, top=5):
        """밴 추천: 상대가 고를 확률(라인별 픽률) × 그 라인에서의 강함이 큰 챔피언. [(챔피언, 라인, 강함 %p, 위협 점수)]"""
        best = {}
        for r in range(5):
            tot = max(1, self.role_total.get(r, 1))
            for c, n in self.games.get(r, {}).items():
                if c in taken or n < self.min_games:
                    continue
                w = self.champ.get((r, c), 0.0) + self.offrole_delta(r, c)
                if w <= 0:
                    continue
                score = (n / tot) * w * (1.5 if r == my_role else 1.0)  # 내 맞라인 상대는 더 중요
                if score > best.get(c, (None, None, None, 0))[3]:
                    best[c] = (c, r, round(25 * w, 1), score)
        return sorted(best.values(), key=lambda x: -x[3])[:top]

    def recommend(self, my_role, allies, enemies, bans=(), top=10, sort="win"):
        taken = {c for c in list(allies) + list(enemies) + list(bans) if c is not None}
        cands = {c: n for c, n in self.games.get(my_role, {}).items()
                 if c not in taken and n >= self.min_games}
        rows = []
        open_roles = [r for r in range(5) if enemies[r] is None]
        pools = {r: self.pool(r, taken, COUNTER_SHARE) for r in open_roles}
        for c in cands:
            us = list(allies)
            us[my_role] = c
            pairs = self.expected_pairs(us, enemies, taken | {c})
            team = self.expected_team(us, enemies, taken | {c})
            off = self.offrole_delta(my_role, c)
            exp = pairs + team + off
            # 카운터 위험: 상대가 남은 라인에 '내 챔피언과의 상성'이 가장 나쁜 챔피언을 고를 때,
            # 그 라인의 평균적인 픽보다 얼마나 더 손해인지 (내 픽에만 해당하는 손해)
            worst_delta, worst_by = 0.0, None
            for r in open_roles:
                pool = {e: p for e, p in pools[r].items() if e != c}
                z = sum(pool.values()) or 1
                inter = {e: self.interaction(my_role, c, r, e) for e in pool}
                avg = sum(pool[e] * inter[e] for e in pool) / z
                for e, v in inter.items():
                    if v - avg < worst_delta:
                        worst_delta, worst_by = v - avg, (r, e)
            rows.append({"champ": c, "win": sigmoid(exp), "worst": sigmoid(exp + worst_delta), "worst_by": worst_by,
                         "offrole": round(25 * off, 1) if off else 0.0, "share": self.role_share(my_role, c),
                         "games": self.games[my_role].get(c, 0), "parts": self.breakdown(us, enemies, my_role),
                         "team": team,
                         # 조합 적합도 (로짓): 챔피언 자체 강함을 뺀, 이 판의 상성·듀오·팀 조합 몫
                         "fit": exp - self.champ.get((my_role, c), 0.0) - off - self.fit_base.get((my_role, c), 0.0)})
        if rows:
            avg_team = sum(r["team"] for r in rows) / len(rows)
            for r in rows:
                r["parts"].append(round(25 * (r["team"] - avg_team), 1))  # 다른 후보 평균 대비 조합 기여
        for r in rows:
            r["score"] = rec_score(r["win"], r["fit"])
        rows.sort(key=lambda x: -x[sort])
        return rows if top is None else rows[:top]


# ---------------------------------------------------------------- 대화형 화면

def ask(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        sys.exit(0)


def parse_list(model, text, allow_empty_slots):
    out, errors = [], []
    for tok in text.replace(",", " ").split():
        if allow_empty_slots and tok in EMPTY:
            out.append(None)
            continue
        cid, err = model.find(tok)
        if err:
            errors.append(err)
        out.append(cid)
    return out, errors


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    path = os.path.join(HERE, "model.json")
    if not os.path.exists(path):
        print("model.json이 없어요. 먼저 모델학습.bat을 실행하세요.")
        return
    m = Model(path)
    print(f"=== 롤 밴픽 추천 === (학습 경기 {m.meta['matches']:,}판, 패치 {', '.join(m.meta['patches'])}, "
          f"그 라인 {m.min_games:,}판 이상인 챔피언만 추천)")
    print("챔피언 이름은 띄어쓰기 없이 입력하세요 (예: 리신, 미스포츈). 앞 글자만 써도 돼요.")
    print(f"내 숙련도: {len(m.my_mastery)}개 챔피언 정보 있음" if m.my_mastery
          else "내 숙련도: 없음 (내숙련도받기.bat을 실행하면 내가 해 본 챔피언을 표시해요)")
    print()
    while True:
        while True:
            role_txt = ask("내 라인? (탑/정글/미드/원딜/서폿): ")
            if norm(role_txt) in ROLE_ALIASES:
                my_role = ROLE_ALIASES[norm(role_txt)]
                break
            print("  탑, 정글, 미드, 원딜, 서폿 중에 입력하세요.")
        while True:
            txt = ask("우리 팀 (탑 정글 미드 원딜 서폿 순서, 아직 모르면 -): ")
            allies, errs = parse_list(m, txt, True)
            if errs:
                print("  " + "\n  ".join(errs))
                continue
            allies = (allies + [None] * 5)[:5]
            allies[my_role] = None
            break
        while True:
            txt = ask("상대 팀 (순서 상관없이 보이는 챔피언만, 없으면 엔터): ")
            enemy_ids, errs = parse_list(m, txt, False)
            if errs:
                print("  " + "\n  ".join(errs))
                continue
            enemy_ids = [e for e in enemy_ids if e is not None][:5]
            break
        while True:
            txt = ask("밴된 챔피언 (없으면 엔터): ")
            bans, errs = parse_list(m, txt, False)
            if errs:
                print("  " + "\n  ".join(errs))
                continue
            break
        enemies = m.assign_roles(enemy_ids, [None] * 5)
        if enemy_ids:
            print("  상대 라인 추정: " + ", ".join(f"{ROLE_KO[r]} {m.names[c]}" for r, c in enumerate(enemies) if c))
        allrows = m.recommend(my_role, allies, enemies, bans, top=None, sort="score")
        rows, hidden = [], 0
        for r in allrows:                       # 위에서부터 10개 채우는 동안 숨긴 비주류 픽 수도 셈
            if len(rows) >= 10:
                break
            if m.keep(r):
                rows.append(r)
            else:
                hidden += 1
        print(f"\n[{ROLE_KO[my_role]} 추천]  승률과 조합을 함께 본 순서 / 예상 승률 = 지금 조합 기준 / 카운터 당하면 = 상대가 남은 픽으로 이 챔피언 카운터를 골랐을 때")
        print(f"{'순위':>3}  {'챔피언':<10} {'예상 승률':>8} {'카운터 당하면':>12}   {'데이터':>7}   기여(챔피언/시너지/상성/조합 %p)")
        for i, r in enumerate(rows, 1):
            wb = f" ({m.names[r['worst_by'][1]]})" if r["worst_by"] else ""
            p = r["parts"]
            tags = []
            if m.is_rare(r):
                tags.append(f"장인 픽(이 라인 {r['share'] * 100:.0f}%)")
            pts = m.my_mastery.get(r["champ"], 0)
            if pts:
                tags.append(f"내 숙련 {pts / 10000:.1f}만" if pts >= 10000 else f"내 숙련 {pts:,}")
            print(f"{i:>3}  {m.names[r['champ']]:<10} {r['win'] * 100:>7.1f}% {r['worst'] * 100:>8.1f}%{wb:<10} "
                  f"{r['games']:>6,}판   {p[0]:+.1f} / {p[1]:+.1f} / {p[2]:+.1f} / {p[3]:+.1f}"
                  + (f"   [{', '.join(tags)}]" if tags else ""))
        if hidden:
            print(f"  (비주류 라인 픽 {hidden}개는 숨겼어요: 그 챔피언 장인들의 승률이라서. 해 본 챔피언이면 보여요."
                  + ("" if m.my_mastery else " 내숙련도받기.bat을 한 번 실행하면 내 챔피언을 알 수 있어요.") + ")")
        if rows:
            best = list(allies)
            best[my_role] = rows[0]["champ"]
            print(f"\n  1순위로 고르면 우리 팀: {m.team_notes(best)}")
        print("\n※ 조합만 본 확률이라 실력·숙련도 차이는 반영되지 않아요. 1~2%p 차이면 손에 익은 챔피언이 더 나아요.")
        if ask("\n엔터 = 새로 추천받기, q = 끝내기: ").lower() == "q":
            break
        print()


if __name__ == "__main__":
    main()
