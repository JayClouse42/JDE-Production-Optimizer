"""
Frobozz vs MRP vs Weighted-by-Demand — randomized Color Factory trials.

Design
-------
Each trial is a randomly generated color factory, MORE complex than the demo:
  - 4-7 base colors (each with starting stock, unit cost, 0-2 purchase orders)
  - 6-12 products in a 3-level recipe DAG (Level 1 = base-only, Level 2/3 consume
    earlier-level products + base), with shared inputs so products compete
  - 1-2 production runs (recipes) per product at different weeks, so late orders
    can be served by a second run after purchase orders arrive (like GB in the demo)
  - 1-2 orders per product, due weeks at/after a production run

Three methods, same factory:
  - MRP:      greedy, orders filled in due-date order, one unit at a time.
              Evaluated with the MRP sim: orders fill FIRST, higher-level recipes
              only get the excess after earlier orders are full (the demo's rule).
  - Weighted: greedy, each step fills the order with the lowest fill-ratio.
              Evaluated with the Stage-2-first sim (recipes claim intermediates
              before orders ship), the demo's rule for non-MRP plans.
  - Frobozz by units: exact MILP optimum. Maximize units filled; among max-units
              plans, maximize profit (lexicographic tie-break). This is the
              optimum the demo's augmented-Lagrangian settle targets: on the
              demo factory the MILP gives 22 units, matching the app's
              Frobozz-by-units (22 units, $211).

Metrics per method per trial: units filled, revenue, base cost, profit,
profit margin (profit / revenue).

Statistics: repeated-measures ANOVA across the 3 methods (units, profit,
margin), paired t-tests Frobozz-vs-MRP and Frobozz-vs-Weighted, win rates.
"""

import numpy as np
import pandas as pd
from scipy.optimize import milp, LinearConstraint, Bounds


# ---------------------------------------------------------------- factory ----
def gen_factory(rng):
    n_base = int(rng.integers(4, 8))
    base_names = ["Blue", "Yellow", "Red", "White", "Black", "Cyan", "Magenta"][:n_base]
    bases = {}
    for b in base_names:
        pos = []
        for _ in range(int(rng.integers(0, 3))):
            pos.append((int(rng.integers(5, 16)), int(rng.integers(2, 6))))
        bases[b] = {"start": int(rng.integers(15, 31)),
                    "cost": int(rng.integers(1, 4)),
                    "pos": pos}

    n_prod = int(rng.integers(6, 13))
    levels = []
    for i in range(n_prod):
        levels.append(1 + (i % 3) if n_prod >= 6 else 1 + (i % 2))
    rng.shuffle(levels)
    if 2 not in levels:
        levels[0] = 2
    if 3 not in levels and n_prod >= 7:
        levels[1] = 3

    products = []   # {name, level, price}
    recipes = []    # {name, product, level, week, bom}
    by_level = {1: [], 2: [], 3: []}
    for i, lv in enumerate(levels):
        name = f"P{i+1}"
        week = 2 * lv - 1 + int(rng.integers(0, 2))  # L1:1-2, L2:3-4, L3:5-6
        bom = {}
        if lv == 1:
            inputs = rng.choice(base_names, size=int(rng.integers(2, 4)), replace=False)
            for inp in inputs:
                bom[inp] = int(rng.integers(1, 4))
        else:
            earlier = by_level[lv - 1] + (by_level[lv - 2] if lv == 3 else [])
            n_prod_in = int(rng.integers(1, 3))
            prod_inputs = list(rng.choice(earlier, size=min(n_prod_in, len(earlier)),
                                          replace=False))
            for inp in prod_inputs:
                bom[inp] = int(rng.integers(1, 3))
            n_base_in = int(rng.integers(0, 3))
            if n_base_in:
                for inp in rng.choice(base_names, size=min(n_base_in, len(base_names)),
                                      replace=False):
                    bom[inp] = int(rng.integers(1, 4))
        products.append({"name": name, "level": lv})
        by_level[lv].append(name)
        recipes.append({"name": f"{name}a", "product": name, "level": lv,
                        "week": week, "bom": dict(bom)})
        # ~35% of products get a second, later production run (same BOM)
        if rng.random() < 0.35:
            week2 = min(8, week + int(rng.integers(3, 5)))
            recipes.append({"name": f"{name}b", "product": name, "level": lv,
                            "week": week2, "bom": dict(bom)})

    # unit base cost (recursive over product inputs) + price = cost * markup
    prod_by_name = {p["name"]: p for p in products}
    cost = {}
    for p in sorted(products, key=lambda x: x["level"]):
        r = next(r for r in recipes if r["product"] == p["name"])
        c = 0.0
        for inp, q in r["bom"].items():
            c += q * (bases[inp]["cost"] if inp in bases else cost[inp])
        cost[p["name"]] = c
    for p in products:
        p["price"] = max(5, int(round(cost[p["name"]] * rng.uniform(1.3, 2.5))))

    orders = []
    for p in products:
        for j in range(int(rng.integers(1, 3))):
            run_weeks = [r["week"] for r in recipes if r["product"] == p["name"]]
            orders.append({
                "key": f"{p['name']}o{j+1}",
                "product": p["name"],
                "week": int(min(run_weeks) + rng.integers(0, 3)),
                "need": int(rng.integers(3, 9)),
                "price": p["price"],
            })
    return {"bases": bases, "products": products, "recipes": recipes,
            "orders": orders}


def demo_factory():
    """The hand-built demo factory (validation target: Frobozz-by-units =
    22 units / $211, MRP = 22 units / $173, Weighted = 15 / $147)."""
    bases = {"Blue": {"start": 20, "cost": 2, "pos": [(10, 4)]},
             "Yellow": {"start": 20, "cost": 1, "pos": [(10, 4)]},
             "Red": {"start": 20, "cost": 2, "pos": [(10, 4)]},
             "White": {"start": 20, "cost": 1, "pos": [(10, 4)]}}
    products = [
        {"name": "Green", "level": 1, "price": 12},
        {"name": "Orange", "level": 1, "price": 8},
        {"name": "Purple", "level": 1, "price": 14},
        {"name": "Brown", "level": 2, "price": 30},
        {"name": "Lavender", "level": 2, "price": 22},
        {"name": "Violet", "level": 2, "price": 30},
    ]
    recipes = [
        {"name": "GA", "product": "Green", "level": 1, "week": 1,
         "bom": {"Blue": 2, "Yellow": 1, "White": 1}},
        {"name": "GB", "product": "Green", "level": 1, "week": 5,
         "bom": {"Blue": 2, "Yellow": 1, "White": 1}},
        {"name": "O", "product": "Orange", "level": 1, "week": 2,
         "bom": {"Red": 1, "Yellow": 3}},
        {"name": "P", "product": "Purple", "level": 1, "week": 3,
         "bom": {"Red": 2, "Blue": 1}},
        {"name": "B", "product": "Brown", "level": 2, "week": 4,
         "bom": {"Green": 1, "Orange": 1}},
        {"name": "L", "product": "Lavender", "level": 2, "week": 5,
         "bom": {"Purple": 1, "White": 1}},
        {"name": "V", "product": "Violet", "level": 2, "week": 6,
         "bom": {"Purple": 1, "Red": 2, "Yellow": 2, "White": 2}},
    ]
    orders = [
        {"key": "Green1", "product": "Green", "week": 1, "need": 5, "price": 12},
        {"key": "Orange", "product": "Orange", "week": 2, "need": 3, "price": 8},
        {"key": "Purple", "product": "Purple", "week": 3, "need": 5, "price": 14},
        {"key": "Brown", "product": "Brown", "week": 4, "need": 5, "price": 30},
        {"key": "Green5", "product": "Green", "week": 5, "need": 5, "price": 12},
        {"key": "Lavender", "product": "Lavender", "week": 5, "need": 5, "price": 22},
        {"key": "Violet", "product": "Violet", "week": 6, "need": 5, "price": 30},
    ]
    return {"bases": bases, "products": products, "recipes": recipes,
            "orders": orders}


# ------------------------------------------------------------- simulation ----
def base_avail(factory, base, week):
    b = factory["bases"][base]
    return b["start"] + sum(q for q, w in b["pos"] if w <= week)


def sim(factory, mixing, mode):
    """Chronological simulation of a production plan (mixing: recipe -> qty).
    mode 'mrp': per week, per level ascending: produce level-L recipes, then
    fill level-L orders (orders claim intermediates before higher-level recipes).
    mode 's2f': per week: produce ALL recipes, then fill ALL orders (recipes
    claim intermediates before orders ship)."""
    prod_by_name = {p["name"]: p for p in factory["products"]}
    lots = {p["name"]: [] for p in factory["products"]}  # (week, qty)
    base_used = {b: 0 for b in factory["bases"]}
    produced = {r["name"]: 0 for r in factory["recipes"]}
    filled = {o["key"]: 0 for o in factory["orders"]}
    rev = 0.0

    def lot_sum(name, max_week):
        return sum(q for w, q in lots[name] if w <= max_week)

    def take(name, max_week, qty):
        left = qty
        new_lots = []
        for w, q in lots[name]:
            if left > 0 and w <= max_week and q > 0:
                t = min(q, left)
                q -= t
                left -= t
            if q > 0:
                new_lots.append((w, q))
        lots[name] = new_lots
        return qty - left

    def produce(r):
        maxq = mixing.get(r["name"], 0)
        if maxq <= 0:
            return
        for inp, q in r["bom"].items():
            if inp in factory["bases"]:
                avail = base_avail(factory, inp, r["week"]) - base_used[inp]
            else:
                avail = lot_sum(inp, r["week"] - 1)  # intermediates: earlier weeks only
            maxq = min(maxq, avail // q)
        maxq = max(0, maxq)
        if maxq <= 0:
            return
        for inp, q in r["bom"].items():
            if inp in factory["bases"]:
                base_used[inp] += maxq * q
            else:
                take(inp, r["week"] - 1, maxq * q)
        produced[r["name"]] += maxq
        lots[r["product"]].append((r["week"], maxq))

    def fill(o):
        nonlocal rev
        avail = lot_sum(o["product"], o["week"])
        f = min(o["need"] - filled[o["key"]], avail)
        if f <= 0:
            return
        take(o["product"], o["week"], f)
        filled[o["key"]] += f
        rev += f * o["price"]

    weeks = sorted({r["week"] for r in factory["recipes"]} |
                   {o["week"] for o in factory["orders"]})
    levels = sorted({p["level"] for p in factory["products"]})
    for w in weeks:
        if mode == "mrp":
            for lv in levels:
                for r in factory["recipes"]:
                    if r["week"] == w and r["level"] == lv:
                        produce(r)
                for o in factory["orders"]:
                    if o["week"] == w and prod_by_name[o["product"]]["level"] == lv:
                        fill(o)
        else:  # s2f
            for r in sorted(factory["recipes"], key=lambda x: (x["level"], x["week"])):
                if r["week"] == w:
                    produce(r)
            for o in factory["orders"]:
                if o["week"] == w:
                    fill(o)

    cost = sum(base_used[b] * factory["bases"][b]["cost"] for b in base_used)
    units = sum(filled.values())
    return {"filled": filled, "produced": produced, "base_used": base_used,
            "rev": rev, "cost": cost, "profit": rev - cost, "units": units,
            "margin": (rev - cost) / rev if rev > 0 else 0.0}


# ------------------------------------------------------------------ greedy ----
def make_move(factory, product, qty, due_week):
    """Production deltas to make `qty` units of product in time for due_week.
    Picks the latest recipe for the product with week <= due_week; inputs must
    be produced before the consuming recipe's week. Returns None if impossible."""
    prod_by_name = {p["name"]: p for p in factory["products"]}
    delta = {}

    def rec(name, q, max_week):
        cands = [r for r in factory["recipes"]
                 if r["product"] == name and r["week"] <= max_week]
        if not cands:
            return False
        r = max(cands, key=lambda x: x["week"])
        delta[r["name"]] = delta.get(r["name"], 0) + q
        for inp, iq in r["bom"].items():
            if inp in prod_by_name:
                if not rec(inp, q * iq, r["week"] - 1):
                    return False
        return True

    return delta if rec(product, qty, due_week) else None


def greedy(factory, mode, kind):
    """Greedy plan builder. kind='mrp': due-date order, one unit at a time.
    kind='weighted': each step, the order with the lowest fill-ratio."""
    mixing = {r["name"]: 0 for r in factory["recipes"]}
    total_need = sum(o["need"] for o in factory["orders"])
    if kind == "mrp":
        order_units = []
        for o in sorted(factory["orders"], key=lambda x: (x["week"], x["product"])):
            order_units.extend([o] * o["need"])
        for o in order_units:
            cur = sim(factory, mixing, mode)["filled"][o["key"]]
            if cur >= o["need"]:
                continue
            mv = make_move(factory, o["product"], 1, o["week"])
            if mv is None:
                continue
            trial = dict(mixing)
            for k, v in mv.items():
                trial[k] = trial.get(k, 0) + v
            if sim(factory, trial, mode)["filled"][o["key"]] > cur:
                mixing = trial
    else:  # weighted
        # Accept a move when TOTAL units rise (not only the target order's
        # fill): two orders for the same product due the same week share the
        # pool, and the earlier-listed one may take the unit. On failure,
        # skip to the next-lowest-ratio order instead of stopping outright.
        stuck = set()
        for _ in range(total_need):
            stuck = set()  # re-evaluate every order after each accepted move
            cur_units = sim(factory, mixing, mode)["units"]
            fills = sim(factory, mixing, mode)["filled"]
            candidates = [o for o in factory["orders"]
                          if fills[o["key"]] < o["need"] and o["key"] not in stuck]
            if not candidates:
                break
            candidates.sort(key=lambda x: fills[x["key"]] / x["need"])
            accepted = False
            for o in candidates:
                mv = make_move(factory, o["product"], 1, o["week"])
                if mv is None:
                    stuck.add(o["key"])
                    continue
                trial = dict(mixing)
                for k, v in mv.items():
                    trial[k] = trial.get(k, 0) + v
                if sim(factory, trial, mode)["units"] > cur_units:
                    mixing = trial
                    accepted = True
                    break
                stuck.add(o["key"])
            if not accepted:
                break
    return mixing


# -------------------------------------------------------------------- MILP ----
def frobozz_units(factory):
    """Exact optimum for Frobozz-by-units: max units, then max profit.
    Variables: x_r (production per recipe), f_o (fill per order)."""
    recipes = factory["recipes"]
    orders = factory["orders"]
    bases = factory["bases"]
    prod_names = {p["name"] for p in factory["products"]}
    n_r, n_o = len(recipes), len(orders)
    n = n_r + n_o
    weeks = sorted({r["week"] for r in recipes} | {o["week"] for o in orders})
    ub_x = 500

    def direct_base_cost(r):
        return sum(q * bases[inp]["cost"] for inp, q in r["bom"].items()
                   if inp in bases)

    rows, lbs, ubs = [], [], []

    def add_row(coefs, lb, ub):
        row = np.zeros(n)
        for idx, val in coefs.items():
            row[idx] = val
        rows.append(row)
        lbs.append(lb)
        ubs.append(ub)

    for p in prod_names:
        for w in weeks:
            # (A) intermediate consumption in weeks <= w <= production in weeks < w
            coefs = {}
            for j, r in enumerate(recipes):
                if r["week"] <= w and p in r["bom"] and p not in bases:
                    coefs[j] = coefs.get(j, 0) + r["bom"][p]
            for j, r in enumerate(recipes):
                if r["product"] == p and r["week"] < w:
                    coefs[j] = coefs.get(j, 0) - 1
            if coefs:
                add_row(coefs, -np.inf, 0.0)
            # (B) fills due <= w + consumption <= w <= production <= w
            coefs = {}
            for k, o in enumerate(orders):
                if o["product"] == p and o["week"] <= w:
                    coefs[n_r + k] = coefs.get(n_r + k, 0) + 1
            for j, r in enumerate(recipes):
                if r["week"] <= w and p in r["bom"] and p not in bases:
                    coefs[j] = coefs.get(j, 0) + r["bom"][p]
            for j, r in enumerate(recipes):
                if r["product"] == p and r["week"] <= w:
                    coefs[j] = coefs.get(j, 0) - 1
            if coefs:
                add_row(coefs, -np.inf, 0.0)
    for b in bases:
        for w in weeks:
            coefs = {}
            for j, r in enumerate(recipes):
                if r["week"] <= w and b in r["bom"]:
                    coefs[j] = coefs.get(j, 0) + r["bom"][b]
            if coefs:
                add_row(coefs, -np.inf, base_avail(factory, b, w))
    for k, o in enumerate(orders):
        add_row({n_r + k: 1.0}, -np.inf, float(o["need"]))

    A = np.array(rows) if rows else np.zeros((0, n))
    constraints = LinearConstraint(A, np.array(lbs), np.array(ubs))
    integrality = np.ones(n)
    bounds = Bounds(np.zeros(n),
                    np.array([ub_x] * n_r + [o["need"] for o in orders], dtype=float))

    c1 = np.array([-0.001] * n_r + [-1.0] * n_o)
    r1 = milp(c1, constraints=constraints, integrality=integrality, bounds=bounds)
    assert r1.success, f"MILP step 1 failed: {r1.message}"
    units_star = int(round(sum(r1.x[n_r:])))
    c2 = np.array([direct_base_cost(r) for r in recipes] +
                  [-o["price"] for o in orders])
    eq = LinearConstraint(np.array([[0.0] * n_r + [1.0] * n_o]),
                          [units_star], [units_star])
    r2 = milp(c2, constraints=[constraints, eq], integrality=integrality,
              bounds=bounds)
    assert r2.success, f"MILP step 2 failed: {r2.message}"
    x = np.round(r2.x[:n_r]).astype(int)
    f = np.round(r2.x[n_r:]).astype(int)
    mixing = {r["name"]: int(v) for r, v in zip(recipes, x)}
    rev = float(sum(fi * o["price"] for fi, o in zip(f, orders)))
    cost = float(sum(xi * direct_base_cost(r) for xi, r in zip(x, recipes)))
    filled = {o["key"]: int(fi) for o, fi in zip(orders, f)}
    return {"mixing": mixing, "filled": filled, "rev": rev, "cost": cost,
            "profit": rev - cost, "units": units_star,
            "margin": (rev - cost) / rev if rev > 0 else 0.0}


# ------------------------------------------------------------------- trials ----
def run_trial(factory):
    out = {}
    mrp_mix = greedy(factory, "mrp", "mrp")
    s = sim(factory, mrp_mix, "mrp")
    out["MRP"] = {"units": s["units"], "rev": s["rev"], "cost": s["cost"],
                  "profit": s["profit"], "margin": s["margin"]}
    w_mix = greedy(factory, "s2f", "weighted")
    s = sim(factory, w_mix, "s2f")
    out["Weighted"] = {"units": s["units"], "rev": s["rev"], "cost": s["cost"],
                       "profit": s["profit"], "margin": s["margin"]}
    f = frobozz_units(factory)
    out["Frobozz"] = {"units": f["units"], "rev": f["rev"], "cost": f["cost"],
                      "profit": f["profit"], "margin": f["margin"]}
    return out


def main(n_trials=300, seed=20261215):
    rng = np.random.default_rng(seed)
    demo = demo_factory()
    f = frobozz_units(demo)
    print(f"VALIDATION demo factory: MILP Frobozz-units = {f['units']} units, "
          f"profit ${f['profit']:.0f} (app: 22 units, $211)")
    assert f["units"] == 22, "MILP does not match the app on the demo factory"

    rows = []
    for t in range(n_trials):
        fac = gen_factory(rng)
        res = run_trial(fac)
        n_prod = len(fac["products"])
        n_orders = len(fac["orders"])
        total_need = sum(o["need"] for o in fac["orders"])
        for method, m in res.items():
            rows.append({"trial": t, "method": method,
                         "n_products": n_prod, "n_orders": n_orders,
                         "n_recipes": len(fac["recipes"]),
                         "total_need": total_need,
                         "units": m["units"], "revenue": m["rev"],
                         "cost": m["cost"], "profit": m["profit"],
                         "margin": m["margin"],
                         "fill_rate": m["units"] / total_need if total_need else 0})
        if (t + 1) % 50 == 0:
            print(f"  ... {t+1}/{n_trials} trials done")
    df = pd.DataFrame(rows)
    df.to_csv("/mnt/data/frobozz_trials.csv", index=False)
    print(f"wrote /mnt/data/frobozz_trials.csv ({len(df)} rows)")
    return df


if __name__ == "__main__":
    import sys
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    main(n_trials=n)
